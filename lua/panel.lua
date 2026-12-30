local covers = require("lua.covers")
local M = {}
local ui

function M.kit()
    local theme = mp.get_property_native("user-data/expressive-osc/ui")
    if type(theme) ~= "table" or theme.version ~= 1 or not theme.dir then return end
    if not ui then
        local load = loadfile(theme.dir .. "/ui.lua")
        if not load then return end
        local ok, kit = pcall(load, theme)
        if ok then ui = kit end
    end
    if ui and ui.draw and ui.draw.round then return ui end
end

local section = mp.get_script_name() .. "_correction"
local names = { "Episode", "Status", "Score" }

function M.open(click, cancel)
    if not M.kit() then return end
    ui.clear()
    local draw, panel = ui.draw, { ui = ui }
    local view, hot, held, closing
    local targets, rows, tints, buttons = {}, {}, {}, {}
    local height = ui.spring(0, 410, 38, 0.05)
    local base, base_theme

    local function hit(pos)
        if closing or ui.menu or not pos or not pos.hover then return end
        for _, t in ipairs(targets) do
            if pos.x >= t.x and pos.x < t.right and pos.y >= t.y and pos.y < t.bottom then return t end
        end
    end

    local function hover(_, pos)
        local t = hit(pos)
        local id = t and t.id
        if id ~= hot then hot = id ui.redraw() end
    end

    local function press()
        held = hit(mp.get_property_native("mouse-pos"))
        if held then ui.capture(true) ui.redraw() end
    end

    local function release()
        local t = hit(mp.get_property_native("mouse-pos"))
        local before = held
        held = nil
        ui.capture(false)
        ui.redraw()
        if t and before and t.id == before.id then click(t.action, t.step) end
    end

    local function wheel(step)
        local t = hit(mp.get_property_native("mouse-pos"))
        if t and type(t.action) == "number" and t.action <= 3 then click(t.action, step) end
    end

    local function paint(put, theme, w, h, dt, p, _, above)
        if not view then return end -- the window is gone
        local S, C = math.min(theme.scale, w / 408, h / 510), theme.colors
        local x, y = theme.left * theme.scale, theme.top * theme.scale
        local search = view.match and 149 or 44
        local lines = view.message and draw.wrap(view.message, 13 * S, 500, 344 * S, 4)
        height.t = search + 38 + (lines and (20 + 18 * #lines) or view.count > 0 and 3 + 61 * math.ceil(view.count / 2) or 0)
        if height.x == 0 then height:set(height.t) end
        local tall = height:step(dt)
        local right, bottom = x + 380 * S, y + tall * S
        local area = { x0 = x, y0 = y, x1 = right, y1 = bottom }
        if not closing then
            ui.capture(held ~= nil, { area })
            mp.set_mouse_area(x, y, right, bottom, section)
        end
        local stable = p == 1 and theme.top == theme.rest and tall == height.t
        local only = stable and base == view and base_theme == theme
        local a, clip = 1, ""
        if not only then
            a, clip = ui.grow(put, C, S, x, y, 380 * S, tall * S, p)
            base, base_theme = stable and view or nil, theme
            if p >= 1 and tall < height.t then
                clip = ("{\\clip(%g,%g,%g,%g)}"):format(x, y, right, bottom - 6 * S)
            end
        end
        local function emit(event) if event then above(clip .. event) end end
        local function box(dx, dy, width, high, radius, fill)
            emit(draw.shape(draw.rect(x + dx*S, y + dy*S, width*S, high*S, radius*S), fill, a))
        end
        local function label(text, dx, dy, size, ink, align, weight, extra)
            emit(draw.text(text, x + dx*S, y + dy*S, size*S, ink, a, { an = align or 4, weight = weight, extra = extra }))
        end
        targets = {}
        local function target(action, dx, dy, width, high, step)
            local id = tostring(action) .. ":" .. (step or "")
            targets[#targets + 1] = {
                id = id, action = action, step = step, x = x + dx*S, y = y + dy*S,
                right = x + (dx + width)*S, bottom = y + (dy + high)*S,
            }
            return hot == id, held and held.id == id
        end
        local function tint(id, normal, hover_fill, over, down)
            local spring = tints[id] or ui.spring(0, 500, 44)
            tints[id] = spring
            spring.t = down and 1.2 or over and 1 or 0
            return ui.color.mix(normal, hover_fill, spring:step(dt))
        end
        local function row(i, dx, dy, wide, chosen, active, down)
            local r = rows[i] or {}
            rows[i], r.chosen = r, chosen
            ui.row(emit, C, S, r, active, down, i == 0 or i == 4, i >= 3,
                x + dx*S, y + dy*S, wide*S, a, "", dt)
        end
        local function button(id, icon, dx, cy, over, down)
            local scale = buttons[id] or ui.spring(1, 312, 28)
            buttons[id] = scale
            scale.t = down and 0.9 or over and 1.12 or 1
            local z = scale:step(dt)
            if over or down then box(dx - 11*z, cy - 11*z, 22*z, 22*z, 11*z, down and C.primary or C.tone) end
            emit(draw.icon(icon, x + dx*S, y + cy*S, 0.86*S*z, 0, down and C.on_primary or id == "close" and C.dim or C.ink, a))
        end
        local function close_button()
            local over, down = target("close", 341, 6, 33, 32)
            button("close", "close", 357, 22, over, down)
        end
        -- Pictures can neither fade nor be cut off, so each one comes when the plate has grown past it.
        -- Not only at 1: the spring swings back below it once more, and the picture would blink.
        local wide_now, tall_now = 40 + 340 * p - 6, tall * math.min(p, 1) - 6
        local pictures = {}
        local function picture(url, dx, dy, wide, high, radius, fill)
            local inset = 0.5 / S
            box(dx+inset, dy+inset, wide-2*inset, high-2*inset, radius-inset, fill)
            if only or closing or not url then return end
            pictures[#pictures + 1] = {
                url = url, hidden = ui.menu or a < 0.9 or dx + wide > wide_now or dy + high > tall_now,
                x = math.floor(x + dx*S + 0.5), y = math.floor(y + dy*S + 0.5),
                w = math.floor(wide*S + 0.5), h = math.floor(high*S + 0.5), radius = radius * 180 / wide,
            }
        end
        if view.match then
            picture(view.match.cover, 6, 6, 96, 137, 14, C.box)
            row(0, 105, 6, 269)
            label(draw.fit(view.match.title or "?", 14*S, 600, 218*S), 117, 22, 14, C.ink, 4, 600)
            close_button()
            for i, f in ipairs(view.fields) do
                local top = 6 + 35*i
                local active, down, step_over, step_down
                if f.enabled then
                    for _, step in ipairs({ -1, 1 }) do
                        local over, pressed = target(i, step < 0 and 212 or 341, top, 33, 32, step)
                        if over then step_over = step end
                        if pressed then step_down = step end
                        active, down = active or over, down or pressed
                    end
                    local over, pressed = target(i, 105, top, 269, 32)
                    active, down = active or over, down or pressed
                end
                row(i, 105, top, 269, view.focus == f.name, active, down)
                local cy = top + 16
                label(names[i], 117, cy, 13, C.ink)
                if f.enabled then
                    button(i .. "-", i == 2 and "left" or "minus", 228, cy, step_over == -1, step_down == -1)
                    button(i .. "+", i == 2 and "right" or "plus", 357, cy, step_over == 1, step_down == 1)
                end
                local size = 13
                local rest = f.rest or ""
                -- what both lack is said once
                if i == 3 and not f.enabled and f.value == view.fields[2].value then f.value = "–" end
                local width = draw.width(f.value .. rest, size*S, 600) / S
                if f.enabled and width > 96 then size, width = size * 96 / width, 96 end
                local joint = 293 - width / 2 + draw.width(f.value, size*S, 600)/S
                label(f.value, joint, cy, size, f.enabled and C.ink or C.dim, 6, 600)
                label(rest, joint, cy, size, active and C.ink or C.dim, 4, 600)
            end
        else
            box(6, 6, 368, 32, 14, C.box)
            label(view.loading and "Detecting…" or "No match for this file", 18, 22, 13, C.ink)
            close_button()
        end
        local focus = view.focus == "search"
        row(4, 6, search, 321, focus, target(4, 6, search, 321, 32))
        if view.searching then label("Searching…", 315, search+16, 12, C.dim, 6) end
        emit(draw.icon("search", x + 24*S, y + (search+16)*S, 0.83*S, 0, C.dim, a))
        local room, caret = view.searching and 200 or 270, 40
        if view.query == "" then label("Type to search anime", 44, search+16, 13, C.dim)
        else
            local length = draw.width(view.query, 13*S) / S
            caret = 40 + math.min(length, room) + 1
            -- of a long one the end stays in sight, where the typing is
            label(view.query, length > room and 40 + room or 40, search+16, 13, C.ink, length > room and 6 or 4, nil,
                length > room and ("\\clip(%d,0,%d,%d)"):format(x + 40*S, x + (40+room)*S, h) or nil)
        end
        if focus then box(caret, search+8, 1.5, 16, 0, C.ink) end
        local accent = view.ready and view.changed
        local over, down
        if view.ready then over, down = target("save", 330, search, 44, 32) end
        local fill = tint("save", accent and C.primary or C.box, accent and C.ink or C.press, over, down)
        box(330, search, 44, 32, 14, fill)
        emit(draw.icon("check", x+352*S, y+(search+16)*S, S, 0, accent and C.on_primary or C.dim, a))
        for i, line in ipairs(lines or {}) do label(line, 18, search+36+i*18, 13, C.dim) end
        for i = 1, view.count do
            local result = view.results[i]
            local dx, dy = 6 + (i-1)%2*185.5, search+38+math.floor((i-1)/2)*61
            if not result then
                box(dx, dy, 182.5, 58, 14, C.box)
            else
                local active, pressed = target(i+4, dx, dy, 182.5, 58)
                local chosen = i == view.selected
                local tone = tint(i, chosen and C.tone or C.box, chosen and C.press or C.hover, active, pressed)
                box(dx, dy, 182.5, 58, 14, tone)
                picture(result.cover, dx+6, dy+6, 32, 46, 8, C.surface)
                label(draw.fit(result.title or "?", 13*S, 600, 125*S), dx+48, dy+20, 13, C.ink, 4, 600)
                label(result.detail, dx+48, dy+38, 12, (active or pressed) and C.ink or C.dim)
            end
        end
        if not only and not closing then covers.draw(pictures, draw.round) end
        if not only then
            local before = hot
            hover(nil, mp.get_property_native("mouse-pos"))
            if hot ~= before then ui.moving = true end
        end
        return only
    end

    function panel.update(next_view)
        next_view.count = next_view.waiting and view and view.count or #next_view.results
        view, base = next_view, nil
        ui.redraw()
    end
    function panel.close()
        closing = true
        mp.unobserve_property(hover)
        ui.close()
    end
    ui.panel(paint)
    ui.cleared = function()
        covers.draw({})
        ui.cleared = nil
        mp.disable_key_bindings(section) -- only now, or a double click on the way out reaches mpv
        if not closing then cancel() end
    end
    mp.set_key_bindings({
        { "MBTN_LEFT", release, press }, { "MBTN_LEFT_DBL", "ignore" },
        { "WHEEL_UP", function() wheel(1) end }, { "WHEEL_DOWN", function() wheel(-1) end },
    }, section, "force")
    mp.set_mouse_area(0, 0, 0, 0, section)
    mp.enable_key_bindings(section, "allow-hide-cursor")
    mp.observe_property("mouse-pos", "native", hover)
    return panel
end

return M
