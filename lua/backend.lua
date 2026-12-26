local msg = require("mp.msg")
local utils = require("mp.utils")
local config = require("lua.config")

local M = {}

-- Windows installs often only put the py launcher on PATH; `current` moves on once one can't be started.
local interpreters = { { "python3" } }
if mp.get_property("platform") == "windows" then
    interpreters = { { "python" }, { "py", "-3" } }
end
local current = 1
local last_path -- of the file played last, for corrections made once it has ended
local entry_point = utils.join_path(config.script_dir, "anilistUpdater.py")

-- ani-cli plays remote streams, so the filename means nothing and the media title is used instead.
-- It names them with --force-media-title="<title> Episode <n>" on the command line.
function M.is_stream()
    return (mp.get_property("path") or ""):match("^%a+://") ~= nil
end

function M.is_ani_cli()
    local title = mp.get_property("options/force-media-title") or ""
    return M.is_stream()
        and mp.get_property_bool("option-info/force-media-title/set-from-commandline", false)
        and title:find("Episode %d[%d.]*$") ~= nil
end

-- What identifies the current file to the backend.
function M.get_path()
    if not mp.get_property("path") then
        return last_path or ""
    end
    local title = mp.get_property("media-title")
    if M.is_ani_cli() and title and title ~= "" then
        -- a "/" would be read as a folder
        return (title:gsub("/", " "))
    end

    local path = mp.get_property("path")
    if M.is_stream() then
        -- a query string can hold secrets such as an api_key
        path = path:gsub("[?#].*$", "")
    else
        -- Linux can report the working directory without a trailing slash
        local directory = mp.get_property("working-directory") or ""
        if not directory:find("[/\\]$") then
            directory = directory .. "/"
        end
        -- "path" is sometimes absolute and sometimes relative
        path = utils.join_path(directory, path)
    end

    if (path:match("([^/\\]+)$") or ""):lower() == "file.mp4" and title and title ~= "" then
        return title
    end
    return path
end

mp.register_event("file-loaded", function()
    last_path = M.get_path()
end)

local function last_line(text)
    local last
    for line in (text or ""):gmatch("[^\r\n]+") do
        last = line
    end
    return last
end

-- Always returns a response table; a crashed backend becomes an error response.
local function decode(success, result)
    if not success or not result then
        return { ok = false, kind = "error", message = "Couldn't run " .. interpreters[current][1] .. "." }
    end
    if result.killed_by_us then
        return { ok = false, kind = "cancelled" }
    end
    if result.error_string == "init" then
        local tried = {}
        for _, interpreter in ipairs(interpreters) do
            tried[#tried + 1] = table.concat(interpreter, " ")
        end
        return {
            ok = false,
            kind = "error",
            message = "Couldn't start Python (tried: " .. table.concat(tried, ", ") .. "). Is Python 3.11+ installed?",
        }
    end

    local response = utils.parse_json(result.stdout or "")
    if type(response) == "table" and response.kind then
        return response
    end

    local error_string = result.error_string ~= "" and result.error_string or nil
    local reason = last_line(result.stderr) or error_string or ("exit status " .. tostring(result.status))
    return { ok = false, kind = "error", message = reason }
end

-- Updates and corrections under way. mpv kills them when it quits, so they are started again, detached; one that
-- had already reached AniList does nothing new the second time.
local writing = {}

mp.register_event("shutdown", function()
    for args in pairs(writing) do
        -- Captured only to keep the response off the terminal
        mp.command_native_async({
            name = "subprocess",
            args = args,
            capture_stdout = true,
            capture_stderr = true,
            playback_only = false,
            detach = true,
        }, function() end)
    end
end)

-- Run an action in the Python backend. `callback` receives the response:
-- { ok, kind = "success" | "skip" | "error" | "cancelled", message, info }
function M.call(action, fields, callback)
    local request = { action = action, path = M.get_path(), options = config.python_options }
    for key, value in pairs(fields) do
        request[key] = value
    end

    -- An argument, not stdin_data: mpv on Windows connects the child's stdin to NUL.
    local payload = utils.format_json(request)

    local function run()
        local args = {}
        for _, part in ipairs(interpreters[current]) do
            args[#args + 1] = part
        end
        args[#args + 1] = entry_point
        args[#args + 1] = payload
        writing[args] = (action == "update" or action == "correct") or nil

        mp.command_native_async({
            name = "subprocess",
            args = args,
            capture_stdout = true,
            capture_stderr = true,
            -- Detection is moot once the file changes, but a write must finish.
            playback_only = action == "info",
        }, function(success, result)
            writing[args] = nil
            -- 9009: the Windows Store alias of python starts, but only prints that Python isn't installed
            local missing = success
                and result
                and (result.error_string == "init" or (result.status == 9009 and (result.stdout or "") == ""))
            if missing and current < #interpreters then
                current = current + 1
                return run()
            end

            local response = decode(success, result)
            -- The backend's trace only matters when something went wrong; --msg-level=all=v shows it always.
            local log = response.kind == "success" and msg.verbose or msg.info
            for line in ((success and result and result.stderr) or ""):gmatch("[^\r\n]+") do
                log(line)
            end
            if response.message and response.kind ~= "cancelled" then
                (response.kind == "error" and msg.error or msg.info)(response.message)
            end
            callback(response)
        end)
    end

    run()
end

return M
