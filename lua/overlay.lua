-- The correction overlay: the detected anime with its episode, status and score, and a search for another one.

local covers = require("lua.covers")

local panel = require("lua.panel")
local M = {}

local STATUSES = { "CURRENT", "PAUSED", "DROPPED", "COMPLETED", "REPEATING", "PLANNING" }
local STATUS_LABELS = {
    CURRENT = "Watching",
    PAUSED = "Paused",
    DROPPED = "Dropped",
    COMPLETED = "Completed",
    REPEATING = "Rewatching",
    PLANNING = "Planning",
}
local FORMAT_LABELS = { TV_SHORT = "Short", MOVIE = "Movie", SPECIAL = "Special", MUSIC = "Music" }
local FIELDS = { "episode", "status", "score", "search" }
-- Everyone picks their own score system on AniList. The backend reports it, and scores are sent in it.
local SCORE_FORMATS = {
    POINT_100 = { max = 100, step = 1 },
    POINT_10_DECIMAL = { max = 10, step = 0.1, decimal = true },
    POINT_10 = { max = 10, step = 1 },
    POINT_5 = { max = 5, step = 1 },
    POINT_3 = { max = 3, step = 1, labels = { ":(", ":|", ":)" } },
}
-- Typing waits this long before searching, so a word costs about one request
local DEBOUNCE = 0.4
local MIN_QUERY = 2
local MAX_RESULTS = 8
local NEEDS_TOKEN = "Needs an AniList token"
-- U+FEFF stops libass from reading what follows as part of an override
local JOINER = "\239\187\191"

local deps
local osd = mp.create_osd_overlay("ass-events")
local state = { active = false }
local applying = false
-- Search results by title. Outlives the overlay, so reopening it or retyping costs nothing.
local memo = {}
-- The last known scores by anime ID, to show at once while they are read again.
local scores = {}
-- What the last answer said about the user: { signed_out, score_format }
local account = {}

local function escape(text)
    text = tostring(text):gsub("%c", " ")
    return (text:gsub("[\\{}]", { ["\\"] = "\\" .. JOINER, ["{"] = "\\{", ["}"] = "}" .. JOINER }))
end

local function key_of(text)
    return text:match("^%s*(.-)%s*$"):lower()
end

-- Drawing. Laid out in a window 1280 units wide and at least 720 high; colors are BGR.

local WHITE, YELLOW, BLACK = "FFFFFF", "4FCBFF", "000000"
local LEFT, TOP = 24, 24
local BIG_W, BIG_H, SMALL_W, SMALL_H = 90, 128, 64, 90
local SEARCH_Y = TOP + BIG_H + 26
local SHELF_Y, SHELF_STEP = SEARCH_Y + 22, SMALL_W + 14

local function color(value)
    return "{\\1c&H" .. value .. "&}"
end

-- Everything the user's own OSD style could change
local function style(size)
    return string.format(
        "\\q2\\fs%d\\b0\\i0\\shad0\\1a&H00&\\1c&H%s&\\3c&H%s&", size, WHITE, BLACK
    )
end

local canvas -- { shapes, shadows, texts, pictures } of the frame being drawn

local function rect(x, y, w, h, fill, extra)
    table.insert(canvas.shapes, string.format(
        "{\\an7\\pos(%g,%g)%s\\bord0\\1c&H%s&%s\\p1}m 0 0 l %g 0 %g %g 0 %g",
        x, y, style(20), fill, extra or "\\blur0", w, w, h, h
    ))
end

-- `y` is the middle of the line. A soft shadow lies under the outlined text, as there is no background.
local function text(x, y, size, markup)
    local start = string.format("{\\an4\\pos(%g,%g)%s", x, y, style(size))
    table.insert(canvas.shadows, start .. "\\1a&HFF&\\3a&H78&\\bord2\\blur3}" .. markup)
    table.insert(canvas.texts, start .. "\\3a&H00&\\bord1.2\\blur0}" .. markup)
end

local function picture(url, x, y, big, selected)
    local w, h = big and BIG_W or SMALL_W, big and BIG_H or SMALL_H
    rect(x - 2, y - 1, w + 4, h + 5, BLACK, "\\1a&H50&\\blur5")
    if selected then
        rect(x - 1.5, y - 1.5, w + 3, h + 3, YELLOW)
    end
    if not covers.ready(url) then
        rect(x, y, w, h, "303030")
    end
    local function pixels(value)
        return math.floor(value * canvas.scale + 0.5)
    end
    table.insert(canvas.pictures, { url = url, x = pixels(x), y = pixels(y), w = pixels(w), h = pixels(h) })
end

-- Results

-- Without an anime there is only the search
local function focused()
    return state.edit and FIELDS[state.focus] or "search"
end

-- The title still to search for, nil when there is nothing to ask
local function missing()
    local title = key_of(state.query)
    if title == "" and state.info and focused() == "search" then
        title = state.title -- other entries of the detected one
    end
    return #title >= MIN_QUERY and not memo[title] and title or nil
end

local function is_current(result)
    return state.info ~= nil and result.id == state.info.anime_id
end

local function collect()
    local typed = key_of(state.query)
    if typed ~= "" then
        return memo[typed] or {}
    elseif not state.info then
        return {}
    end

    -- The current match first, even before anything else is known
    local info = state.info
    local results = { {
        id = info.anime_id,
        title = info.anime_name,
        episodes = info.total_episodes,
        cover = info.cover,
        status = info.current_status,
    } }
    for _, result in ipairs(memo[state.title] or {}) do
        if not is_current(result) and #results < MAX_RESULTS then
            results[#results + 1] = result
        end
    end
    return results
end

local function too_short()
    local typed = key_of(state.query)
    return typed ~= "" and #typed < MIN_QUERY
end

-- Whether what is on the shelf belongs to a search that has been typed over
local function searching()
    return key_of(state.query) ~= ""
        and (too_short() or state.timer:is_enabled() or (state.inflight and missing() ~= nil))
end

-- "2026 TV", with whatever of it is known
local function release(result)
    local format = result.format and (FORMAT_LABELS[result.format] or result.format)
    return table.concat({ result.year or format, result.year and format }, " ")
end

-- Unknown until the score is, so it can't be edited before
local function score_format()
    return state.edit and state.edit.scored and SCORE_FORMATS[account.score_format or ""]
end

-- Without a detected or chosen episode, the backend reads it from the file name
local function from_file()
    return not (state.info and state.info.episode) and not state.episode
end

-- The value of a field, the part of it that follows but isn't edited, and whether it can be changed
local function field_value(name)
    local edit = state.edit
    if name == "episode" then
        local total = edit.result.episodes
        if edit.episode == "" then
            if from_file() then
                return "From the file name", nil, true
            end
            return "–", total and "/" .. total, true
        end
        return edit.episode, total and "/" .. total, true
    elseif account.signed_out then
        return NEEDS_TOKEN
    elseif name == "status" then
        return STATUS_LABELS[edit.status or edit.listed] or "Not on your list", nil, true
    end

    local format = score_format()
    if not format then
        return (state.edit.scored or state.score_failed) and "Unavailable" or "Loading…"
    end
    local value = edit.score or edit.scored
    if value == "" or tonumber(value) == 0 then
        return "None", nil, true
    end
    local label = format.labels and format.labels[tonumber(value)]
    return label or tostring(value), not label and "/" .. format.max or nil, true
end

local function render_match()
    local edit = state.edit
    if not edit then
        return text(LEFT, TOP + 10, 22, state.loading and "Detecting anime…" or "No match for this file")
    end
    picture(edit.result.cover, LEFT, TOP, true)
    local x = LEFT + BIG_W + 16
    text(x, TOP + 10, 22, escape(edit.result.title or "?"))
    for index, name in ipairs(FIELDS) do
        if name ~= "search" then
            local y = TOP + 16 + index * 26
            local value, rest, editable = field_value(name)
            local focus = state.focus == index
            local accent = color(focus and YELLOW or WHITE)
            text(x, y, 18, name:sub(1, 1):upper() .. name:sub(2))
            if focus and editable then
                text(x + 74, y, 18, accent .. "<")
            end
            text(x + 86, y, 18, accent .. escape(value) .. color(WHITE) .. escape(rest or "")
                .. (focus and editable and accent .. "\\h>" or ""))
        end
    end
end

local function shelf()
    local waiting = searching()
    local message = state.notice or state.error
    if not message and not waiting and state.query ~= "" and #state.results == 0 then
        message = "No anime found"
    end
    return message, not message and focused() == "search" and not waiting and (state.query ~= "" or #state.results >= 2), waiting
end

local function changed_score(edit)
    if edit.score then
        local score = tonumber(edit.score) or 0
        return score ~= edit.scored and score or nil
    end
end

local function view()
    local message, show, waiting = shelf()
    local edit = state.edit
    local v = {
        query = state.query, focus = focused(), loading = state.loading, message = message,
        selected = state.selected, fields = {}, results = {},
        waiting = waiting and not message, searching = waiting and not message and not too_short(),
        ready = not waiting and state.results[state.selected] ~= nil,
    }
    if edit then
        v.match = edit.result
        v.changed = (edit.episode ~= "" or from_file()) and (not is_current(edit.result) or edit.status
            or changed_score(edit) or edit.episode ~= tostring(state.info.episode or ""))
        for i = 1, 3 do
            local name = FIELDS[i]
            local value, rest, enabled = field_value(name)
            v.fields[i] = { name = name, value = value, rest = rest, enabled = enabled }
        end
    end
    if show then
        for i, result in ipairs(state.results) do
            v.results[i] = { title = result.title, cover = result.cover, detail = is_current(result) and "Current" or release(result) }
        end
    end
    return v
end

local function render_search()
    local focus = focused() == "search"
    local y = state.edit and SEARCH_Y or TOP + 38
    if state.query == "" then
        text(LEFT, y, 18, color(focus and YELLOW or WHITE) .. "Type to search")
    else
        local caret = focus and color(YELLOW) .. "{\\bord0.5\\p1\\pbo3}m 0 0 m 2 0 l 3 0 3 17 2 17{\\p0}" or ""
        text(LEFT, y, 18, escape(state.query) .. caret)
    end

    local message, show, waiting = shelf()
    if not message and waiting and not too_short() then message = "Searching…" end
    if message then
        return text(LEFT, y + 26, 18, escape(message))
    elseif not show then
        return
    end

    for index, result in ipairs(state.results) do
        local x = LEFT + (index - 1) * SHELF_STEP
        picture(result.cover, x, y + SHELF_Y - SEARCH_Y, false, index == state.selected)
        text(x, y + SHELF_Y - SEARCH_Y + SMALL_H + 14, 14, escape(is_current(result) and "Current" or release(result)))
    end
end

local function render()
    local width, height = mp.get_osd_size()
    if not state.active or not width or width <= 0 or height <= 0 then
        return
    end

    if state.panel then return state.panel.update(view()) end
    local scale = math.min(width / 1280, height / 720)
    canvas = { scale = scale, shapes = {}, shadows = {}, texts = {}, pictures = {} }
    render_match()
    render_search()

    local lines = {}
    for _, layer in ipairs({ canvas.shapes, canvas.shadows, canvas.texts }) do
        for _, line in ipairs(layer) do
            lines[#lines + 1] = line
        end
    end
    osd.res_x, osd.res_y = width / scale, height / scale
    osd.data = table.concat(lines, "\n")
    osd:update()
    covers.draw(canvas.pictures)
end

-- Edit the selected result. An episode chosen before stays, as it is the file's; status and score are the entry's.
local function select_result()
    local result = state.results[state.selected]
    if not result then
        return
    end
    local edit = state.edits[result.id]
    if not edit then
        local known = state.current_score
        edit = {
            listed = result.status,
            scored = known and known.id == result.id and known.value or result.score or scores[result.id],
        }
        state.edits[result.id] = edit
    end
    edit.result = result
    if edit == state.edit then
        return
    end
    state.edit, edit.typing = edit, false
    edit.episode = state.episode or tostring(state.info and state.info.episode or "")
    -- One past the end is left for the user to choose, unless there is only one it can be
    if result.episodes and (tonumber(edit.episode) or 0) > result.episodes then
        edit.episode = result.episodes == 1 and "1" or ""
    end
end

local refresh

-- Search for a title, or only read the score without one. The score of the current match comes along until known.
local function request(title)
    state.inflight = state.inflight or title ~= nil
    local requested_by = state
    local id = state.info and not state.current_score and state.info.anime_id or nil
    deps.backend.call("search", { query = title, anime_id = id }, function(response)
        local score = response.score
        if response.ok then
            account.signed_out, account.score_format = not score, score and score.format
            if title then
                memo[title] = response.results or {}
            end
        end
        -- the overlay was closed (and maybe reopened) meanwhile; the results are still worth keeping
        if state ~= requested_by then
            return
        end
        if id and response.ok then
            state.current_score = { id = id, value = score and score.value or 0 }
            scores[id] = score and state.current_score.value
            if state.edits[id] then
                state.edits[id].scored = state.current_score.value
            end
        end
        state.score_failed = not response.ok
        if not title then
            return render()
        end
        state.inflight = false
        if not state.active or state.timer:is_enabled() then
            return
        elseif not response.ok and missing() == title then
            -- Asking again would likely fail too; typing does
            state.results = collect()
            state.error = response.message
            return render()
        end
        refresh()
    end)
end

-- Fill the shelf for what is typed. Only a search not made before costs a request; one request at a time,
-- and a finished one re-checks what was typed meanwhile.
function refresh()
    state.error = nil
    local title = missing()
    if title and not state.inflight then
        request(title)
    end
    if not searching() then
        state.results = collect()
        state.selected = math.max(1, math.min(state.selected, #state.results))
        select_result()
    end
    render()
end

-- The typed title changed: show it now, search once typing pauses.
local function edited()
    state.timer:kill()
    state.selected, state.error = 1, nil
    if state.query ~= "" and missing() then
        state.timer:resume()
        render()
    else
        refresh()
    end
end

local function append(typed)
    local edit, name = state.edit, focused()
    -- A title, whichever field is focused; only the score can be typed too
    if name ~= "score" or typed:find("[%a\128-\255]") then
        typed = state.query == "" and typed:gsub("^%s+", "") or typed
        if typed == "" then
            return
        end
        state.focus = #FIELDS
        state.query = state.query .. typed
        return edited()
    end

    -- The first key replaces the value that was there; one that would make it invalid does nothing
    local format = score_format()
    local score = (edit.typing and edit.score or "") .. typed
    if format and score:match(format.decimal and "^%d+%.?%d?$" or "^%d+$") and tonumber(score) <= format.max then
        edit.score, edit.typing = score, true
    end
    render()
end

local function backspace()
    local edit, name = state.edit, focused()
    if name == "search" then
        if state.query == "" then
            return
        end
        state.query = state.query:gsub("[\1-\127\194-\244][\128-\191]*$", "")
        return edited()
    elseif name == "score" and score_format() then
        edit.score, edit.typing = tostring(edit.score or edit.scored):sub(1, -2), true
    end
    render()
end

local function clear_field()
    local edit, name = state.edit, focused()
    if name == "search" then
        state.query = ""
        return edited()
    elseif name == "score" and score_format() then
        edit.score, edit.typing = "", true
    end
    render()
end

local function search_for(pasted)
    state.focus = #FIELDS
    state.query = state.query .. pasted
    edited()
end

local function paste()
    -- mpv 0.40+ can read the clipboard itself, and from 0.42 on some platforms only once told to update it
    mp.command_native({ "update-clipboard", "text" }, true)
    local text = mp.get_property("clipboard/text")
    if text and text ~= "" then
        return search_for((text:gsub("[\r\n]+$", "")))
    end

    local platform = mp.get_property("platform")
    local args = { "xclip", "-selection", "clipboard", "-o" }
    if platform == "windows" then
        args = { "powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw" }
    elseif platform == "darwin" then
        args = { "pbpaste" }
    elseif os.getenv("XDG_SESSION_TYPE") == "wayland" then
        args = { "wl-paste" }
    end

    mp.command_native_async({ name = "subprocess", args = args, capture_stdout = true }, function(success, result)
        if success and result and result.status == 0 and result.stdout then
            search_for((result.stdout:gsub("[\r\n]+$", "")))
        else
            state.notice = "Couldn't paste."
            render()
        end
    end)
end

local bindings = {}

local function close()
    state.active = false
    state.timer:kill()
    covers.close()
    if state.panel then state.panel.close() else osd:remove() end
    for name in pairs(bindings) do
        mp.remove_key_binding(name)
    end
    bindings = {}
end

local function submit()
    if state.generation ~= deps.generation() then
        close()
        return deps.message("File changed. Edits cancelled.", 3)
    end

    local edit = state.edit
    if searching() or not state.results[state.selected] then
        return
    elseif edit.episode == "" and not from_file() then
        state.focus, state.notice = 1, "Choose the episode"
        return render()
    end

    local correction = {
        anime_id = edit.result.id,
        episode = tonumber(edit.episode),
        status = edit.status,
        score = changed_score(edit),
    }
    local info, generation = state.info, state.generation
    close()
    deps.message("Saving changes…", 2)

    applying = true
    deps.backend.call("correct", { info = info, correction = correction }, function(response)
        applying = false
        memo = {} -- the list statuses in it may have changed
        if response.ok and correction.score then
            scores[correction.anime_id] = correction.score
        end
        if response.ok and response.info and generation == deps.generation() then
            deps.set_info(response.info)
        end
        deps.notify(response, true)
    end)
end

local function move_focus(step)
    if state.edit then
        state.edit.typing = false
        state.focus = (state.focus + step - 1) % #FIELDS + 1
        refresh() -- focusing the search looks up what else has the title
    end
end

local function step_status(edit, step)
    -- An entry that isn't on the list can also be left off it
    local options = edit.listed and {} or { false }
    for _, status in ipairs(STATUSES) do
        options[#options + 1] = status
    end
    local index = 1
    for i, status in ipairs(options) do
        if status == (edit.status or edit.listed or false) then
            index = i
        end
    end
    local status = options[(index + step - 1) % #options + 1]
    edit.status = status and status ~= edit.listed and status or nil
end

-- Left and Right change the focused value, or walk the search results.
local function adjust(step)
    local edit, name = state.edit, focused()
    if name == "search" then
        if not searching() and #state.results > 0 then
            state.selected = math.max(1, math.min(#state.results, state.selected + step))
            select_result()
        end
        return render()
    end

    edit.typing = false
    if name == "episode" then
        local total = edit.result.episodes
        -- From none, Right starts at the first and Left at the last
        local from = tonumber(edit.episode) or (step < 0 and total and total + 1 or 0)
        edit.episode = tostring(math.max(1, math.min(total or math.huge, from + step)))
        state.episode = edit.episode
    elseif name == "status" and not account.signed_out then
        step_status(edit, step)
    elseif name == "score" and score_format() then
        local format = score_format()
        local value = tonumber(edit.score or edit.scored) or 0
        edit.score = string.format("%g", math.max(0, math.min(format.max, value + step * format.step)))
    end
    render()
end

-- Up and Down walk the rows of results first, which the panel shows two abreast.
local function move_row(step)
    local _, shown = shelf()
    if state.panel and shown and #state.results > 0 then
        local row, last = math.ceil(state.selected / 2), math.ceil(#state.results / 2)
        if step > 0 or row > 1 then
            if row + step <= last then
                adjust(2 * step)
            end
            return
        end
    end
    move_focus(step)
end

local function click(target, step)
    if not state.active then return end
    state.notice = nil
    if target == "save" then return submit() end
    if target == "close" then return close() end
    if target > #FIELDS then
        state.selected = target - #FIELDS
        select_result()
        return render()
    end
    if step then
        state.focus = target
        return adjust(step)
    end
    if state.edit then move_focus(target - state.focus) end
end

local function bind(key, handler, flags)
    local name = "correct_overlay_" .. key
    bindings[name] = true
    mp.add_forced_key_binding(key, name, function(event)
        if state.panel and state.panel.ui.menu then return end
        state.notice = nil
        handler(event)
    end, flags)
end

local function prefill(info)
    state.info, state.loading = info, false
    state.edits, state.edit = {}, nil -- made without the detected episode, if a search was faster
    if info then
        local guess = info.guessed_name
        state.title = key_of(guess and guess ~= "" and guess or info.anime_name or "")
        -- Other entries of the title too, so they are there once the search is focused
        local wanted = state.query == "" and not state.inflight and #state.title >= MIN_QUERY and not memo[state.title]
        request(wanted and state.title or nil)
    end
    refresh()
end

local function open()
    if state.active then
        return
    end
    state = {
        active = true,
        generation = deps.generation(),
        loading = true,
        query = "",
        results = {},
        selected = 1,
        focus = 1,
        edits = {}, -- by anime ID, a result and the changes to it
        edit = nil, -- the one of the selected result, once there is one
    }

    state.timer = mp.add_timeout(DEBOUNCE, refresh, true)

    bind("ESC", close)
    bind("ENTER", submit)
    bind("KP_ENTER", submit)
    bind("TAB", function() move_focus(1) end)
    bind("Shift+TAB", function() move_focus(-1) end)
    bind("DOWN", function() move_row(1) end)
    bind("UP", function() move_row(-1) end)
    bind("LEFT", function() adjust(-1) end, { repeatable = true })
    bind("RIGHT", function() adjust(1) end, { repeatable = true })
    bind("BS", backspace, { repeatable = true })
    bind("DEL", clear_field)
    bind("Ctrl+v", paste)
    bind("any_unicode", function(event)
        local typed = event.key_text or ""
        -- "press" is text from the terminal or an input method
        if event.event ~= "up" and typed ~= "" and not typed:find("[\r\n]") then
            append(typed)
        end
    end, { repeatable = true, complex = true })

    state.panel = panel.open(click, close)
    if not state.panel then mp.osd_message("", 0) end
    render()
    local opened = state
    deps.ensure_info(function(info)
        if state == opened and state.active then
            prefill(info)
        end
    end)
end

-- Whether a correction is on its way to AniList.
function M.applying()
    return applying
end

-- Whether the user is correcting the current file, so its detection may be wrong.
function M.correcting()
    return applying or (state.active and state.generation == deps.generation())
end

-- deps: backend, notify(response, manual), ensure_info(callback), generation(), set_info(info)
function M.init(dependencies)
    deps = dependencies
    covers.on_ready = render
    mp.observe_property("osd-dimensions", "native", render)
    mp.add_key_binding("c", "correct_anime_id", open)
end

return M
