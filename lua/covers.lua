-- AniList covers for the correction overlay. Scripts can't decode images, so another mpv turns each one into raw
-- pixels, once and at one size, and the player scales them (needs mpv 0.38).

local M = {}

-- overlay-add slots, away from the ones popular scripts use (thumbfast: 42)
local FIRST_SLOT = 50
local WIDTH, HEIGHT = 180, 256

local covers = {} -- by URL: { path, job, ready }
local kept -- the URL that stays decoded while the overlay is closed
local shown = 0

local function temp_path()
    local path = os.tmpname()
    if mp.get_property("platform") == "windows" and path:sub(1, 1) == "\\" then
        path = (os.getenv("TEMP") or ".") .. path
    end
    return path
end

local function load(url)
    if covers[url] then
        return
    end
    local cover = { path = temp_path() }
    covers[url] = cover
    local size = WIDTH .. ":" .. HEIGHT
    cover.job = mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        args = {
            "mpv", "--no-config", "--really-quiet", "--no-ytdl", "--no-audio", "--frames=1", "--network-timeout=10",
            "--vf=lavfi=[scale=" .. size .. ":force_original_aspect_ratio=increase,crop=" .. size .. ",format=bgra]",
            "--ovc=rawvideo", "--of=rawvideo", "--o=" .. cover.path, "--", url,
        },
    }, function(success, result)
        cover.job = nil
        if covers[url] ~= cover then
            os.remove(cover.path)
        elseif success and result.status == 0 then
            cover.ready = true
            M.on_ready()
        end
    end)
end

local function drop(url)
    local cover = covers[url]
    covers[url] = nil
    if cover.job then
        mp.abort_async_command(cover.job)
    end
    os.remove(cover.path)
end

function M.ready(url)
    return url and covers[url] and covers[url].ready
end

-- Show these covers and no others, loading the missing ones. pictures: { url, x, y, w, h } in pixels.
function M.draw(pictures)
    for i = 1, math.max(shown, #pictures) do
        local picture, id = pictures[i], FIRST_SLOT + i - 1
        if picture and picture.url then
            load(picture.url)
        end
        if picture and M.ready(picture.url) then
            mp.command_native({
                name = "overlay-add", id = id, x = picture.x, y = picture.y, file = covers[picture.url].path,
                offset = 0, fmt = "bgra", w = WIDTH, h = HEIGHT, stride = WIDTH * 4, dw = picture.w, dh = picture.h,
            })
        else
            mp.command_native({ "overlay-remove", id })
        end
    end
    shown = #pictures
end

-- Have a cover ready for when the overlay opens, and keep it when it closes.
function M.keep(url)
    if kept and kept ~= url and covers[kept] then
        drop(kept)
    end
    kept = url
    if url then
        load(url)
    end
end

function M.close()
    M.draw({})
    for url, cover in pairs(covers) do
        if url ~= kept or not (cover.ready or cover.job) then
            drop(url)
        end
    end
end

mp.register_event("shutdown", function()
    kept = nil
    M.close()
end)

return M
