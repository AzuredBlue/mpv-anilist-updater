-- The correction overlay: fix the detected anime, episode mapping and status, and set the score.

local M = {}

local STATUSES = { "CURRENT", "PAUSED", "DROPPED", "COMPLETED", "REPEATING", "PLANNING" }
local FIELDS = { "anime", "episode", "status", "score" }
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
local SELECTED = "{\\1c&H00D7FF&}"
local NORMAL = "{\\1c&HFFFFFF&}"
-- U+FEFF stops libass from reading what follows as part of an override
local JOINER = "\239\187\191"

local deps
local osd = mp.create_osd_overlay("ass-events")
local state = { active = false }
local applying = false
-- Search results by query. Outlives the overlay, so reopening it or retyping costs nothing.
local memo = {}

local function escape(text)
    return (tostring(text):gsub("[\\{}]", { ["\\"] = "\\" .. JOINER, ["{"] = "\\{", ["}"] = "}" .. JOINER }))
end

local function score_format()
    return SCORE_FORMATS[state.score_format or ""]
end

local function score_text()
    local format = score_format()
    if not format then
        return state.score_error or (state.score_loading and "loading..." or "(needs a detected anime)")
    elseif state.score == "" then
        return "(not scored)"
    end

    local value = tonumber(state.score)
    local text = string.format("%s / %g", state.score, format.max)
    if not value then
        return text
    elseif value == 0 then
        return text .. " (clears the score)"
    end
    return format.labels and format.labels[value] and (format.labels[value] .. " " .. text) or text
end

local function field_text(name)
    local text = {
        anime = state.query ~= "" and state.query or "(type a title, or paste an AniList URL/ID)",
        episode = state.episode ~= "" and state.episode or "(optional, relative episode)",
        status = STATUSES[state.status_index],
        score = score_text(),
    }
    return text[name]
end

local function describe(result)
    local parts = { result.title or "?" }
    for _, part in ipairs({ result.format or "", result.year or "", result.episodes and (result.episodes .. " eps") or "" }) do
        if part ~= "" then
            parts[#parts + 1] = part
        end
    end
    if result.status then
        parts[#parts + 1] = "[" .. result.status .. "]"
    end
    return table.concat(parts, " \194\183 ")
end

local function render()
    if not state.active then
        return
    end
    local width, height = mp.get_osd_size()
    if not width or width == 0 or height == 0 then
        return
    end

    local info = state.info or {}
    local detected = state.loading and "Detecting anime..."
        or string.format(
            "%s\\N{\\fs20}ID: %s | Episode: %s | Status: %s",
            escape(info.anime_name or "Unknown"),
            info.anime_id or "?",
            info.episode or "?",
            info.anime_id and (info.current_status or "not on your list") or "?"
        )

    local lines = {}
    local labels = { anime = "Anime", episode = "Corrected episode", status = "Status", score = "Score" }
    for index, name in ipairs(FIELDS) do
        lines[#lines + 1] = string.format(
            "{\\fs22}%s %s: %s",
            state.focus == index and ">" or "  ",
            labels[name],
            escape(field_text(name))
        )
        if name == "anime" then
            for i, result in ipairs(state.results) do
                lines[#lines + 1] = string.format(
                    "{\\fs20}%s    %s %s",
                    i == state.selected and SELECTED or NORMAL,
                    i == state.selected and "\226\150\182" or " ",
                    escape(describe(result))
                )
            end
            if state.inflight then
                lines[#lines + 1] = NORMAL .. "{\\fs18}    Searching..."
            elseif state.error then
                lines[#lines + 1] = NORMAL .. "{\\fs18}    " .. escape(state.error)
            end
            lines[#lines + 1] = NORMAL
        end
    end

    osd.res_x, osd.res_y = width, height
    osd.data = table.concat({
        "{\\an7\\pos(40,50)\\fs30\\bord2\\shad0}Correction",
        "{\\fs20}Detected: " .. detected,
        "",
        table.concat(lines, "\\N"),
        "",
        "{\\fs18}Type to search | Up/Down: pick result | Tab: next field | Left/Right: change status/score",
        "{\\fs18}Enter: submit | Esc: cancel | Ctrl+V: paste | Backspace: delete | Del: clear field",
    }, "\\N")
    osd:update()
end

local function extract_id(text)
    local id = tonumber(text:match("anilist%.co/anime/(%d+)") or text:match("^(%d+)$"))
    return id and id > 0 and id or nil
end

local function key_of(text)
    return text:match("^%s*(.-)%s*$"):lower()
end

-- Work out what the search box offers for its text. Only a title long enough and not seen before
-- costs a request; one request at a time, and a finished one re-checks what was typed meanwhile.
local function refresh()
    if not state.active then
        return
    end
    local text = key_of(state.query)
    local anilist_id = extract_id(text)
    state.error = nil

    if text == "" then
        state.results = state.detected
    elseif anilist_id then
        state.results = { { id = anilist_id, title = "AniList ID " .. anilist_id } }
    elseif memo[text] then
        state.results = memo[text]
    else
        state.results = {}
        if #text >= MIN_QUERY and not state.inflight then
            state.inflight = true
            local requested_by = state
            deps.backend.call("search", { query = text }, function(response)
                local found = response.ok and response.results
                if found then
                    memo[text] = found
                end
                -- the overlay was closed (and maybe reopened) meanwhile; the results are still worth keeping
                if state ~= requested_by then
                    return
                end
                state.inflight = false
                if not found and state.active and key_of(state.query) == text then
                    state.error = response.message
                end
                if state.active and not state.timer:is_enabled() and key_of(state.query) ~= text then
                    return refresh()
                end
                if state.active and key_of(state.query) == text then
                    state.results = memo[text] or {}
                end
                render()
            end)
        end
    end
    state.selected = 1
    render()
end

-- The typed text changed: show it now, search once typing pauses.
local function edited()
    state.timer:kill()
    if FIELDS[state.focus] == "anime" then
        state.timer:resume()
    end
    render()
end

local function append(text)
    local name = FIELDS[state.focus]
    if name == "anime" then
        state.query = state.query .. text
    elseif name == "episode" then
        state.episode = state.episode .. text:gsub("%D", "")
    elseif name == "score" and score_format() then
        -- the first key replaces the score read from AniList
        local base = state.score_edited and state.score or ""
        local typed = text:gsub(score_format().decimal and "[^%d.]" or "%D", "")
        if base:find(".", 1, true) then
            typed = typed:gsub("%.", "")
        end
        state.score, state.score_edited = (base .. typed):sub(1, 6), true
    end
    edited()
end

local function backspace()
    local name = FIELDS[state.focus]
    if name == "anime" then
        state.query = state.query:gsub("[\1-\127\194-\244][\128-\191]*$", "")
    elseif name == "episode" then
        state.episode = state.episode:sub(1, -2)
    elseif name == "score" and score_format() then
        state.score, state.score_edited = state.score:sub(1, -2), true
    end
    edited()
end

local function clear_field()
    local name = FIELDS[state.focus]
    if name == "anime" then
        state.query = ""
    elseif name == "episode" then
        state.episode = ""
    elseif name == "score" and score_format() then
        state.score, state.score_edited = "", true
    end
    edited()
end

local function paste()
    -- mpv 0.40+ can read the clipboard itself, and from 0.42 on some platforms only once told to update it
    mp.command_native({ "update-clipboard", "text" }, true)
    local text = mp.get_property("clipboard/text")
    if text and text ~= "" then
        return append((text:gsub("[\r\n]+$", "")))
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
            append((result.stdout:gsub("[\r\n]+$", "")))
        else
            mp.osd_message("Clipboard paste failed", 2)
        end
    end)
end

local bindings = {}

local function close()
    state.active = false
    state.timer:kill()
    osd:remove()
    for name in pairs(bindings) do
        mp.remove_key_binding(name)
    end
    bindings = {}
end

local function submit()
    if state.generation ~= deps.generation() then
        close()
        return mp.osd_message("The file changed, correction cancelled.", 3)
    end

    local picked = state.results[state.selected]
    if not picked then
        return mp.osd_message("Search for the anime and pick it from the results.", 2)
    end

    local episode
    if state.episode ~= "" then
        episode = tonumber(state.episode)
        if not episode or episode < 1 then
            return mp.osd_message("Episode override must be a positive number.", 2)
        end
    end

    local score
    local format = score_format()
    if format and state.score_edited then
        local text = state.score
        local value = text == "" and 0 or tonumber(text)
        if not text:match(format.decimal and "^%d*%.?%d?$" or "^%d*$") or not value or value > format.max then
            return mp.osd_message(
                string.format("Score must be 0-%g (%s).", format.max, format.decimal and "one decimal" or "whole number"),
                3
            )
        end
        -- Only what was typed is sent; a score read for the detected anime isn't copied to another one.
        if picked.id ~= (state.info or {}).anime_id or value ~= state.score_loaded then
            score = value
        end
    end

    local correction = {
        anime_id = picked.id,
        episode = episode,
        status = state.status_changed and STATUSES[state.status_index] or nil,
        score = score,
    }
    local info, generation = state.info, state.generation
    close()
    mp.osd_message("Applying correction...", 2)

    applying = true
    deps.backend.call("correct", { info = info, correction = correction }, function(response)
        applying = false
        if response.ok and response.info and generation == deps.generation() then
            deps.set_info(response.info)
        end
        deps.notify(response, true)
    end)
end

local function move_focus(step)
    state.focus = (state.focus + step - 1) % #FIELDS + 1
    render()
end

-- Up and Down walk the results while the search box is focused, then leave it.
local function move_selection(step)
    local target = state.selected + step
    if FIELDS[state.focus] == "anime" and target >= 1 and target <= #state.results then
        state.selected = target
        render()
    else
        move_focus(step)
    end
end

-- Left and Right change the status or step the score, whichever field is focused.
local function adjust(step)
    local name = FIELDS[state.focus]
    if name == "status" then
        state.status_index = (state.status_index + step - 1) % #STATUSES + 1
        state.status_changed = true
        render()
    elseif name == "score" and score_format() then
        local format = score_format()
        local value = math.max(0, math.min(format.max, (tonumber(state.score) or 0) + step * format.step))
        state.score, state.score_edited = string.format("%g", value), true
        render()
    end
end

local function bind(key, handler, flags)
    local name = "correct_overlay_" .. key
    bindings[name] = true
    mp.add_forced_key_binding(key, name, handler, flags)
end

local function status_index(status)
    for index, candidate in ipairs(STATUSES) do
        if candidate == status then
            return index
        end
    end
    return 1
end

-- The score is read for the detected anime in the user's score format.
local function load_score(info)
    if not (info and info.anime_id) then
        return
    end
    local requested_by = state
    state.score_loading = true
    deps.backend.call("score", { anime_id = info.anime_id }, function(response)
        if state ~= requested_by then
            return
        end
        state.score_loading = false
        local score = response.ok and response.score
        if score and SCORE_FORMATS[score.format] then
            state.score_format, state.score_loaded = score.format, score.value
            if not state.score_edited then
                state.score = score.value > 0 and string.format("%g", score.value) or ""
            end
        else
            state.score_error = response.message or "Score unavailable."
        end
        render()
    end)
end

-- Prefill what the user hasn't already typed.
local function prefill(info)
    state.info, state.loading = info, false
    load_score(info)
    if info then
        state.detected = info.anime_id
                and { { id = info.anime_id, title = info.anime_name, status = info.current_status } }
            or {}
        if state.query == "" then
            state.results = state.detected
        end
        state.episode = state.episode ~= "" and state.episode or tostring(info.episode or "")
        if not state.status_changed then
            state.status_index = status_index(info.current_status)
        end
    end
    render()
end

local function open()
    state = {
        active = true,
        generation = deps.generation(),
        loading = true,
        focus = 1,
        query = "",
        detected = {},
        results = {},
        selected = 1,
        episode = "",
        status_index = 1,
        status_changed = false,
        score = "",
        score_loaded = 0,
        score_edited = false,
    }

    state.timer = mp.add_timeout(DEBOUNCE, refresh)
    state.timer:kill()

    bind("ESC", close)
    bind("ENTER", submit)
    bind("KP_ENTER", submit)
    bind("TAB", function() move_focus(1) end)
    bind("Shift+TAB", function() move_focus(-1) end)
    bind("DOWN", function() move_selection(1) end)
    bind("UP", function() move_selection(-1) end)
    bind("LEFT", function() adjust(-1) end, { repeatable = true })
    bind("RIGHT", function() adjust(1) end, { repeatable = true })
    bind("BS", backspace, { repeatable = true })
    bind("DEL", clear_field)
    bind("Ctrl+v", paste)
    bind("any_unicode", function(event)
        local text = event.key_text or ""
        -- "press" is text from the terminal or an input method
        if event.event ~= "up" and text ~= "" and not text:find("[\r\n]") then
            append(text)
        end
    end, { repeatable = true, complex = true })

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
    mp.observe_property("osd-dimensions", "native", render)
    mp.add_key_binding("c", "correct_anime_id", open)
end

return M
