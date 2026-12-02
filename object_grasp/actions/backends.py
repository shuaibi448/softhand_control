"""Enumerate HLS serial port candidates without opening a device."""
def serial_ports():
    from serial.tools.list_ports import comports
    return [port.device for port in comports()]
