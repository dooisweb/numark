-- Numark PT01 USB turntable (TI PCM2900): keep it usable, but never let it
-- become the default speaker or microphone automatically.
table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_input.usb-Burr-Brown_from_TI_USB_Audio_CODEC*" } },
    { { "node.name", "matches", "alsa_output.usb-Burr-Brown_from_TI_USB_Audio_CODEC*" } },
  },
  apply_properties = { ["priority.session"] = 100 },
})
