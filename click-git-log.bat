@powershell -NoProfile -ExecutionPolicy Bypass -Command "Add-Type -Namespace Native -Name Win -MemberDefinition '[DllImport(\"kernel32.dll\")] public static extern IntPtr GetConsoleWindow(); [DllImport(\"user32.dll\")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);'; $h=[Native.Win]::GetConsoleWindow(); if ($h -ne [IntPtr]::Zero) { [Native.Win]::ShowWindow($h,3) | Out-Null }"
cd /d "%~dp0"
cmd /c "%~dp0git.bat" -v 3 -r 99 log %*

pause
