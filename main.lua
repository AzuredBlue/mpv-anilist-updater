local panel = require("lua.panel")
local msg = require("mp.msg")
local config = require("lua.config")
local backend = require("lua.backend")
local covers = require("lua.covers")
local overlay = require("lua.overlay")

local silent = config.options.SILENT_MODE

local state = {
    info = nil, -- detected anime for the current file
    generation = 0, -- bumped per file, so late responses for a previous file are dropped
    corrected = nil, -- the info of the last correction, which goes before responses to requests made earlier
    tracked = false, -- whether the current file is updated automatically
    skipped = nil, -- the response that found no anime for it, so it isn't looked up again
    waiting = {}, -- callbacks for the detection in flight
}

local progress_timer

local function message(text, seconds)
    if not panel.kit() or not mp.commandv("script-message-to", "expressive_osc", "message", text, "", seconds) then
        mp.osd_message(text, seconds)
    end
end

local function osd(text, seconds)
    if not silent then
        message(text, seconds or 2)
    end
end

-- Show a backend response. Failures to find or update something are only worth interrupting for
-- when the user asked; real errors always are.
local function notify(response, manual)
    local kind = response.kind
    if kind == "cancelled" then
        return
    elseif kind == "error" then
        message(response.message, 5)
    elseif kind == "skip" then
        if manual then
            osd(response.message, 3)
        end
    elseif response.ok then
        osd(response.message, response.warning and 5 or (manual and 3 or 2))
    end
end

-- Detect the anime once; everyone who asks meanwhile shares the same request.
-- callback(info, response) gets a nil info when detection failed.
local function ensure_info(callback)
    if state.info or state.skipped then
        return callback and callback(state.info, state.skipped)
    end
    table.insert(state.waiting, callback or function() end)
    if #state.waiting > 1 then
        return
    end

    local generation = state.generation
    backend.call("info", {}, function(response)
        if generation ~= state.generation then
            return
        end
        state.info = state.corrected or (response.ok and response.info or nil)
        state.skipped = response.kind == "skip" and response or nil
        if state.info then
            covers.keep(state.info.cover)
            local detected = (state.info.anime_name or "?") .. " #" .. (state.info.episode or "?")
            msg.info("Detected anime: " .. detected)
            if config.options.SHOW_DETECTED_ANIME then
                osd((state.info.anime_name or "?") .. " · Episode " .. (state.info.episode or "?"))
            end
        end

        local waiting = state.waiting
        state.waiting = {}
        for _, waiter in ipairs(waiting) do
            waiter(state.info, response)
        end
    end)
end

-- Without an info the backend detects the anime itself, or keeps the file for later if AniList can't be reached.
-- It isn't waited for here, as a detection is killed when the file changes and the update would go with it.
local function update_anilist(manual)
    if not (state.info or mp.get_property("path")) then
        return message("No file playing.", 3)
    elseif state.skipped and not state.info then
        return notify(state.skipped, manual)
    elseif manual then
        osd("Updating AniList…", 2)
    end

    local generation, corrected = state.generation, state.corrected
    backend.call("update", { info = state.info }, function(result)
        if result.ok and result.info and generation == state.generation and corrected == state.corrected then
            state.info = result.info
            progress_timer:kill()
        end
        notify(result, manual)
    end)
end

local function open(target, folder)
    local platform = mp.get_property("platform")
    local args = { "xdg-open", target }
    if platform == "windows" then
        -- start would read & and ^ in a folder name as cmd syntax
        args = folder and { "explorer", target } or { "cmd", "/c", "start", "", target }
    elseif platform == "darwin" then
        args = { "open", target }
    end
    mp.command_native({ name = "subprocess", args = args, detach = true })
end

local function launch_anilist()
    ensure_info(function(info, response)
        if info then
            osd("Opening AniList…")
            open("https://anilist.co/anime/" .. info.anime_id)
        elseif response.kind ~= "cancelled" then
            notify(response, true)
        else
            message("Anime info unavailable.", 3)
        end
    end)
end

local function open_folder()
    local path = mp.get_property("path")
    if not path then
        return msg.warn("No file playing.")
    elseif backend.is_stream() then
        return message("Local files only.", 2)
    end
    open(path:match("(.+)[/\\]") or mp.get_property("working-directory"), true)
end

-- The last frame starts just before 100%, so that is never reached
local threshold = config.options.UPDATE_PERCENTAGE
if threshold > 99 and threshold <= 100 then
    threshold = 99
end

-- Update once the video is far enough along. percent-pos doesn't move while paused.
local function update_if_watched()
    local percent = mp.get_property_number("percent-pos")
    if percent and percent >= threshold then
        progress_timer:kill()
        update_anilist(false)
    end
end

progress_timer = mp.add_periodic_timer(1, function()
    if not overlay.correcting() then
        update_if_watched()
    end
end, true)

-- For what was watched since the last tick, or while a correction was left open
mp.add_hook("on_unload", 50, function()
    if progress_timer:is_enabled() and not overlay.applying() then
        update_if_watched()
    end
end)

mp.register_event("file-loaded", function()
    progress_timer:kill()
    state.generation = state.generation + 1
    state.info, state.corrected, state.skipped, state.waiting = nil, nil, nil, {}
    state.tracked = false

    if not backend.is_ani_cli() and (backend.is_stream() or not config.is_eligible(backend.get_path())) then
        return
    end

    -- Detect early so the update and the keybinds have the info ready
    ensure_info()
    state.tracked = true
    progress_timer:resume()
end)

mp.register_event("end-file", function()
    progress_timer:kill()
end)

mp.add_key_binding("ctrl+a", "update_anilist", function() update_anilist(true) end)
mp.add_key_binding("ctrl+b", "launch_anilist", launch_anilist)
mp.add_key_binding("ctrl+d", "open_folder", open_folder)

overlay.init({
    message = message,
    backend = backend,
    notify = notify,
    ensure_info = ensure_info,
    generation = function() return state.generation end,
    set_info = function(info)
        local old = state.info or {}
        state.info, state.corrected = info, info
        covers.keep(info.cover)
        -- An update already made went to another entry or episode, so the corrected one is still due
        if state.tracked and (info.anime_id ~= old.anime_id or info.episode ~= old.episode) then
            progress_timer:resume()
        end
    end,
})
