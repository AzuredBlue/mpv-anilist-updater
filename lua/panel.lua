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
    if ui and ui.draw.round then return ui end
end

return M
