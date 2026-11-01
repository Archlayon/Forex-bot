Option Explicit

Dim fso, shell, appDirectory, pythonw, launcher, command
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

appDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(appDirectory, "venv\Scripts\pythonw.exe")
launcher = fso.BuildPath(appDirectory, "start_native_desk.py")

If Not fso.FileExists(pythonw) Then
    MsgBox "Could not find the project Python launcher:" & vbCrLf & pythonw, vbCritical, "Forex Trading Desk"
    WScript.Quit 1
End If

If Not fso.FileExists(launcher) Then
    MsgBox "Could not find the native app launcher:" & vbCrLf & launcher, vbCritical, "Forex Trading Desk"
    WScript.Quit 1
End If

command = """" & pythonw & """ """ & launcher & """"
On Error Resume Next
shell.Run command, 0, False
If Err.Number <> 0 Then
    MsgBox "Could not start Forex Trading Desk:" & vbCrLf & Err.Description, vbCritical, "Forex Trading Desk"
    WScript.Quit 1
End If
On Error GoTo 0
