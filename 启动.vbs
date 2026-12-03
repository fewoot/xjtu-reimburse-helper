' XJTU Reimbursement Assistant - silent launcher (no console window)
' Double-click this file to start the app in the background.
Option Explicit

Dim fso, sh, base, script, pyw, cands, i, ok
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

base   = fso.GetParentFolderName(WScript.ScriptFullName)
script = base & "\app\server.py"

If Not fso.FileExists(script) Then
  MsgBox "Cannot find app\server.py next to this file.", 16, "XJTU Reimbursement Assistant"
  WScript.Quit 1
End If

cands = Array(sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"), _
              sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"), _
              sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"), _
              sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe"), _
              "C:\Python313\pythonw.exe", _
              "C:\Python312\pythonw.exe", _
              "C:\Python311\pythonw.exe")

pyw = "pythonw.exe"
For i = 0 To UBound(cands)
  If fso.FileExists(cands(i)) Then
    pyw = cands(i)
    Exit For
  End If
Next

sh.CurrentDirectory = base

On Error Resume Next
sh.Run """" & pyw & """ """ & script & """", 0, False
If Err.Number <> 0 Then
  MsgBox "Failed to start: " & Err.Description & vbCrLf & vbCrLf & _
         "Try running start.bat to see the error message.", 16, "XJTU Reimbursement Assistant"
  Err.Clear
End If
