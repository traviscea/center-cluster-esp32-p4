/*
 * Display clock fix for ESP32-P4 chips v3.0 and newer.
 *
 * The Waveshare 0.0.1 board package always asks for the display clock used by
 * older chips. That clock is not available on v3.x, so ESP-IDF calls abort() and the
 * board restarts before anything is drawn. Passing 0 lets ESP-IDF pick the
 * right clock for the chip. Waveshare made the same change in package 2.0.1.
 *
 * On older chips this passes the call straight through.
 */
#include "sdkconfig.h"
#include "esp_lcd_mipi_dsi.h"

esp_err_t __real_esp_lcd_new_dsi_bus(const esp_lcd_dsi_bus_config_t *config, esp_lcd_dsi_bus_handle_t *ret_bus);

esp_err_t __wrap_esp_lcd_new_dsi_bus(const esp_lcd_dsi_bus_config_t *config, esp_lcd_dsi_bus_handle_t *ret_bus)
{
#if CONFIG_ESP_REV_MIN_FULL >= 300
    if (config) {
        esp_lcd_dsi_bus_config_t fixed = *config;
        fixed.phy_clk_src = 0;
        return __real_esp_lcd_new_dsi_bus(&fixed, ret_bus);
    }
#endif
    return __real_esp_lcd_new_dsi_bus(config, ret_bus);
}
