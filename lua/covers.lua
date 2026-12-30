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
    for _, variant in pairs(cover.rounded or {}) do os.remove(variant.path) end
end

function M.ready(url)
    return url and covers[url] and covers[url].ready
end

local function rounded(cover, radius, round)
    cover.rounded = cover.rounded or {}
    if cover.rounded[radius] then return cover.rounded[radius] end
    local source = io.open(cover.path, "rb")
    if not source then return end
    local data = source:read(WIDTH * HEIGHT * 4)
    source:close()
    if not data or #data ~= WIDTH * HEIGHT * 4 then return end
    local pixels, width = round(data, WIDTH, HEIGHT, radius)
    local variant = { path = temp_path(), width = width }
    local file = io.open(variant.path, "wb")
    if not file then return end
    local written = file:write(pixels)
    if not file:close() or not written then
        os.remove(variant.path)
        return
    end
    cover.rounded[radius] = variant
    return variant
end

local slots = {}

-- Start decoding during the reveal, but keep bitmaps out of moving ASS layers.
function M.draw(pictures, round)
    for i = 1, math.max(shown, #pictures) do
        local picture, id = pictures[i], FIRST_SLOT + i - 1
        if picture and picture.url then load(picture.url) end
        local cover = picture and not picture.hidden and M.ready(picture.url) and covers[picture.url]
        if cover and round then cover = rounded(cover, picture.radius, round) end
        local old = slots[i]
        if cover then
            local width = cover.width or WIDTH
            local high = picture.cut or picture.h -- cut off below
            if not old or old.path ~= cover.path or old.x ~= picture.x or old.y ~= picture.y
                or old.w ~= picture.w or old.h ~= picture.h or old.cut ~= picture.cut then
                mp.command_native({
                    name = "overlay-add", id = id, x = picture.x, y = picture.y, file = cover.path,
                    offset = 0, fmt = "bgra", w = width, h = math.floor(HEIGHT * high / picture.h + 0.5), stride = width * 4,
                    dw = math.floor(picture.w * width / WIDTH + 0.5), dh = high,
                })
                picture.path = cover.path
                slots[i] = picture
            end
        elseif old then
            mp.command_native({ "overlay-remove", id })
            slots[i] = nil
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
