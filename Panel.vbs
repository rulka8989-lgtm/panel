' Double-click to open the panel window (no console).
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "powershell -NoProfile -ExecutionPolicy Bypass -File """ & dir & "\launcher.ps1"""
CreateObject("WScript.Shell").Run cmd, 0, False
