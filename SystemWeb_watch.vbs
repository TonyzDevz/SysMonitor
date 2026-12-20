' SystemWeb watchdog — keeps the dashboard server alive.
' Starts it at logon (via Startup folder shortcut), and relaunches it
' automatically if it ever crashes. Runs silently, no admin needed.
Dim wsh, wmi, running, procs, p
Set wsh = CreateObject("WScript.Shell")
Set wmi = GetObject("winmgmts:\\.\root\cimv2")

Do
  ' Is a SystemWeb.py instance already running?
  running = False
  Set procs = wmi.ExecQuery("SELECT CommandLine FROM Win32_Process WHERE Name='pythonw.exe'")
  For Each p In procs
    If InStr(p.CommandLine, "SystemWeb.py") > 0 Then running = True
  Next

  If running Then
    WScript.Sleep 60000          ' healthy — re-check in a minute
  Else
    wsh.Run "C:\Python312\pythonw.exe ""E:\_Projects\SySmonitor\SystemWeb.py""", 0, True
    ' (waits here until the server exits — i.e. if it crashes)
    WScript.Sleep 5000           ' brief pause, then relaunch
  End If
Loop