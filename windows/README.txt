Lunos for Windows
=================

Start:      double-click Lunos.cmd (the first start downloads Python from python.org)
Settings:   left-click the sun icon in the taskbar's notification area
Autostart:  right-click the icon > "Start with Windows"
Quit:       right-click the icon > "Quit Lunos"
Settings and log are kept in %LOCALAPPDATA%\Lunos

Remove:     switch "Start with Windows" off, quit, then delete this folder and
            %LOCALAPPDATA%\Lunos

If nothing happens to the brightness:
- Switch DDC/CI on in the monitor's own menu.
- Open http://lunarsensor.local/events in a browser. If no values appear, the laptop
  does not reach the sensor (company VPN, guest Wi-Fi). Try the sensor's IP address
  in the settings.
- Look at the log: right-click the icon > "Show log".

Licenses: Lunos is MIT-licensed. The lib folder contains PySide6/Qt (LGPLv3,
https://www.qt.io), requests and its dependencies, and sseclient-py.
