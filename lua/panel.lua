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
    local targets, rows, tints = {}, {}, {}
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

    local last_p, last_top
    local function paint(put, theme, w, h, dt, p, _, above)
        local S, C = math.min(theme.scale, w / 408, h / 510), theme.colors
        local x, y = theme.left * S, theme.top * S
        local search = view.match and 146 or 41
        local lines = view.message and draw.wrap(view.message, 13 * S, 500, 344 * S, 4)
        height.t = search + 38 + (lines and (14 + 18 * #lines) or 61 * math.ceil(view.count / 2))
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
        local function label(text, dx, dy, size, ink, align, weight)
            emit(draw.text(text, x + dx*S, y + dy*S, size*S, ink, a, { an = align or 4, weight = weight }))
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
            spring.t = down and 1 or over and 0.65 or 0
            return ui.color.mix(normal, hover_fill, spring:step(dt))
        end
        local function row(i, dx, dy, wide, chosen, active, down)
            local r = rows[i] or {}
            rows[i], r.chosen = r, chosen
            ui.row(emit, C, S, r, active, down, i == 0 or i == 4, i >= 3,
                x + dx*S, y + dy*S, wide*S, a, "", dt)
        end
        -- A spring crosses its target at speed before it settles.
        local span = math.max(380, tall)
        local function still(value, goal, previous, scale)
            return value == goal or (previous and math.abs(value - goal)*scale < 0.5
                and math.abs(value - previous)*scale <= 8*dt)
        end
        local visible = not ui.menu and still(p, 1, last_p, span*S) and still(theme.top, theme.rest, last_top, S)
        last_p, last_top = p, theme.top
        local pictures = {}
        local function picture(url, dx, dy, wide, high, radius, fill)
            local inset = 0.5 / S
            box(dx+inset, dy+inset, wide-2*inset, high-2*inset, radius-inset, fill)
            if only or closing or not url then return end
            pictures[#pictures + 1] = {
                url = url, hidden = not visible or dy + high > tall - 6,
                x = math.floor(x + dx*S + 0.5), y = math.floor((theme.rest + dy)*S + 0.5),
                w = math.floor(wide*S + 0.5), h = math.floor(high*S + 0.5), radius = radius * 180 / wide,
            }
        end
        if view.match then
            picture(view.match.cover, 6, 6, 96, 137, 14, C.box)
            row(0, 105, 6, 269)
            label(draw.fit(view.match.title or "?", 14*S, 600, 245*S), 117, 22, 14, C.ink, 4, 600)
            for i, f in ipairs(view.fields) do
                local top = 6 + 35*i
                local active, down, button
                if f.enabled then
                    for _, step in ipairs({ -1, 1 }) do
                        local over, pressed = target(i, step < 0 and 212 or 342, top, 32, 32, step)
                        if over or pressed then button = step end
                        active, down = active or over, down or pressed
                    end
                    local over, pressed = target(i, 105, top, 269, 32)
                    active, down = active or over, down or pressed
                end
                row(i, 105, top, 269, view.focus == f.name, active, down)
                local cy = top + 16
                label(names[i], 117, cy, 14, C.ink)
                if f.enabled then
                    if button then
                        box(button < 0 and 216 or 346, cy-12, 24, 24, 12, down and C.press or C.tone)
                    end
                    label(i == 2 and "‹" or "−", 228, cy, 18, C.ink, 5)
                    label(i == 2 and "›" or "+", 358, cy, 18, C.ink, 5)
                end
                local size = 13
                local rest = f.rest or ""
                local width = draw.width(f.value .. rest, size*S, 600) / S
                if f.enabled and width > 96 then size, width = size * 96 / width, 96 end
                local left = 293 - width / 2
                label(f.value, left, cy, size, f.enabled and C.ink or C.dim, 4, 600)
                label(rest, left + draw.width(f.value, size*S, 600)/S, cy, size, C.dim, 4, 600)
            end
        else
            box(6, 6, 368, 32, 14, C.box)
            label(view.loading and "Detecting…" or "No match for this file", 18, 22, 14, C.ink)
        end
        local focus = view.focus == "search"
        row(4, 6, search, 321, focus, target(4, 6, search, 321, 32))
        if view.searching then label("Searching…", 315, search+16, 12, C.dim, 6) end
        local query, length = draw.fit(view.query, 14*S, 600, (view.searching and 208 or 292)*S)
        if query == "" then label("Type to search", 18, search+16, 14, C.dim)
        else
            label(query, 18, search+16, 14, C.ink, 4, 600)
            if focus then box(20 + length/S, search+8, 2, 16, 1, C.primary) end
        end
        local accent = view.ready and view.changed
        local over, down
        if view.ready then over, down = target("save", 330, search, 44, 32) end
        local fill = tint("save", accent and C.primary or C.box, accent and C.ink or C.press, over, down)
        box(330, search, 44, 32, 14, fill)
        emit(draw.icon("check", x+352*S, y+(search+16)*S, S, 0, accent and C.on_primary or C.dim, a))
        for i, line in ipairs(lines or {}) do label(line, 18, search+37+i*18, 13, C.dim) end
        for i = 1, view.count do
            local result = view.results[i]
            local dx, dy = 6 + (i-1)%2*185.5, search+35+math.floor((i-1)/2)*61
            if not result then
                box(dx, dy, 182.5, 58, 14, C.box)
            else
                local active, pressed = target(i+4, dx, dy, 182.5, 58)
                local chosen = i == view.selected
                local tone = tint(i, chosen and C.tone or C.box, chosen and C.press or C.hover, active, pressed)
                box(dx, dy, 182.5, 58, 14, tone)
                picture(result.cover, dx+6, dy+6, 32, 46, 8, C.surface)
                label(draw.fit(result.title or "?", 13*S, 600, 125*S), dx+48, dy+20, 13, C.ink, 4, 600)
                label(result.detail, dx+48, dy+38, 12, C.dim)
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
        mp.disable_key_bindings(section)
        ui.close()
    end
    ui.panel(paint)
    ui.cleared = function()
        covers.draw({})
        ui.cleared = nil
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
