"""Windows Task Scheduler registration using the current user's interactive token."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from aiteam.desktop.layout import PackageError

from ._common import State, conflict, run, unavailable, uncertain

_TASK_NAME = "AI Team OS Desktop API"

# RegisterTaskDefinition uses TASK_CREATE (2) and TASK_LOGON_INTERACTIVE_TOKEN (3).
# The SID keeps users' task names and logon triggers independent.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__REQUEST__')) | ConvertFrom-Json

function Reply($result) {
    @{ result = $result } | ConvertTo-Json -Compress
}

try {
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $folder = $service.GetFolder('\')
} catch {
    Reply 'unavailable'
    exit
}

try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $sid = $identity.User.Value
    $name = "$($request.name) ($sid)"
    [xml]$desired = $request.xml
    foreach ($element in $desired.SelectNodes("//*[local-name()='UserId']")) {
        $element.InnerText = $sid
    }
    $desired.SelectSingleNode("//*[local-name()='URI']").InnerText = "\$name"
    $definition = $service.NewTask(0)
    $definition.XmlText = $desired.OuterXml

    $task = $null
    try {
        $task = $folder.GetTask($name)
    } catch {
        $exception = $_.Exception
        while ($exception -and $exception.HResult -ne -2147024894) {
            $exception = $exception.InnerException
        }
        if (!$exception) { throw }
    }

    if ($request.operation -eq 'query') {
        if (!$task) { Reply 'absent'; exit }
        $actual = $task.Definition.XmlText
        $sha = [Security.Cryptography.SHA256]::Create()
        $snapshot = [Convert]::ToBase64String($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($actual)))
        @{ result = 'present'; actual = $actual; expected = $definition.XmlText;
           state = [int]$task.State; snapshot = $snapshot } | ConvertTo-Json -Compress
        exit
    }

    if ($request.operation -eq 'create') {
        if ($task) { Reply 'conflict'; exit }
        $null = $folder.RegisterTaskDefinition($name, $definition, 2, $sid, $null, 3, $null)
    } else {
        if (!$task) { Reply 'conflict'; exit }
        $sha = [Security.Cryptography.SHA256]::Create()
        $snapshot = [Convert]::ToBase64String(
            $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($task.Definition.XmlText)))
        if ($snapshot -cne $request.snapshot) { Reply 'conflict'; exit }
        if ($request.operation -eq 'start') {
            $null = $task.Run($null)
        } elseif ($request.operation -eq 'withdraw') {
            if (2, 4 -contains [int]$task.State) {
                $task.Stop(0)
                if (2, 4 -contains [int]$task.State) { Reply 'failed'; exit }
            }
            $folder.DeleteTask($name, 0)
        } else {
            Reply 'unknown'
            exit
        }
    }
    Reply 'ok'
} catch {
    if ($request.operation -eq 'query') { Reply 'unknown' } else { Reply 'failed' }
}
"""


def _task_xml(program: Path) -> str:
    executable = escape(str(program))
    return f"""<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>AI Team OS Desktop API</Description>
    <URI/>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId/></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId/>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{executable}</Command><Arguments>resident</Arguments></Exec></Actions>
</Task>"""


def _xml_tree(source: str) -> str:
    return ElementTree.canonicalize(source, strip_text=False, rewrite_prefixes=True)


def _same_definition(actual: str, expected: str) -> bool:
    # Both XML documents were emitted by ITaskDefinition on the same scheduler.
    # Ignore XML whitespace between elements while keeping action arguments exact.
    try:
        actual_tree, expected_tree = ElementTree.fromstring(actual), ElementTree.fromstring(expected)
        for tree in (actual_tree, expected_tree):
            ElementTree.indent(tree)
        return _xml_tree(ElementTree.tostring(actual_tree, encoding="unicode")) == _xml_tree(
            ElementTree.tostring(expected_tree, encoding="unicode"))
    except (ValueError, ElementTree.ParseError) as exc:
        raise uncertain() from exc


class LoginTask:
    identity = _TASK_NAME

    def __init__(self, program: Path):
        system = Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "")
        if not system.is_absolute():
            raise unavailable()
        self.powershell = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if re.search(r"%[^%]+%", str(program)):
            raise PackageError("invalid_layout", "桌面程序路径包含 Windows 任务计划程序会展开的环境变量。")
        self.definition = _task_xml(program)

    def _call(self, action: str, snapshot: str = "") -> dict:
        request = json.dumps({"operation": action, "name": _TASK_NAME, "xml": self.definition, "snapshot": snapshot})
        payload = base64.b64encode(request.encode("utf-8")).decode("ascii")
        encoded = base64.b64encode(_SCRIPT.replace("__REQUEST__", payload).encode("utf-16-le")).decode("ascii")
        response = run([str(self.powershell), "-NoLogo", "-NoProfile", "-NonInteractive",
                        "-EncodedCommand", encoded], change=action != "query", windows=True)
        try:
            result = json.loads(response.stdout) if not response.returncode else None
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise uncertain()
        if result.get("result") == "unavailable":
            raise unavailable()
        return result

    def inspect(self, owned: bool) -> State:
        result = self._call("query")
        if result.get("result") == "absent":
            return State()
        if result.get("result") != "present":
            raise uncertain()
        if not owned:
            raise conflict(owned)
        actual, expected, state = (result.get(key) for key in ("actual", "expected", "state"))
        if not isinstance(actual, str) or not isinstance(expected, str) or type(state) is not int:
            raise uncertain()
        if not _same_definition(actual, expected) or state == 1:
            raise conflict(owned)
        if state not in {2, 3, 4}:
            raise uncertain()
        digest = base64.b64encode(hashlib.sha256(actual.encode("utf-8")).digest()).decode("ascii")
        if result.get("snapshot") != digest:
            raise uncertain()
        return State(registered=True, loaded=True, running=state == 4, enabled=True, evidence=digest)

    def _change(self, action: str, snapshot: str = "") -> None:
        result = self._call(action, snapshot).get("result")
        if result == "conflict":
            raise conflict(owned=action != "create")
        if result != "ok":
            raise PackageError("manager_command_failed", "Windows 任务计划程序未能完成操作，请检查后重试。")

    def enable(self, state: State) -> None:
        if not state.registered:
            self._change("create")
            state = self.inspect(owned=True)
            if not state.registered:
                raise uncertain()
        if not state.running:
            self._change("start", state.evidence)

    def disable(self, state: State) -> None:
        if state.registered:
            self._change("withdraw", state.evidence)
