"""Exercise sidebar status lookup in real, offscreen UI Automation trees."""
import base64
import json
import os
from pathlib import Path
import subprocess
import unittest


@unittest.skipUnless(os.name == 'nt', 'Windows UI Automation fixture')
class NativeTaskHintTests(unittest.TestCase):
    def test_reads_sibling_status_without_activity_filter_and_preserves_legacy_rows(self):
        source = str(Path(__file__).with_name('activity_ui_hints.ps1')).replace("'", "''")
        program = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,PresentationFramework
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('__SOURCE__', [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw $errors[0].Message }
foreach ($function in $ast.EndBlock.Statements) {
    if ($function -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
        . ([ScriptBlock]::Create($function.Extent.Text))
    }
}
Add-Type -ReferencedAssemblies PresentationFramework,PresentationCore,WindowsBase,System.Xaml -TypeDefinition @"
using System;
using System.Threading;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Automation.Peers;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Threading;

public sealed class TaggedPanel : StackPanel {
    public readonly string TagName;
    public TaggedPanel(string tag) { TagName = tag; }
    protected override AutomationPeer OnCreateAutomationPeer() { return new TaggedPanelPeer(this); }
    private sealed class TaggedPanelPeer : FrameworkElementAutomationPeer {
        public TaggedPanelPeer(TaggedPanel panel) : base(panel) {}
        protected override AutomationControlType GetAutomationControlTypeCore() { return AutomationControlType.Group; }
        protected override string GetClassNameCore() { return ((TaggedPanel)Owner).TagName; }
        protected override bool IsControlElementCore() { return true; }
    }
}

public static class TaskSidebarFixture {
    public static IntPtr Modern;
    public static IntPtr Legacy;
    private static readonly ManualResetEvent Ready = new ManualResetEvent(false);

    private static Image Indicator(string label) {
        var icon = new Image { Width = 16, Height = 16 };
        AutomationProperties.SetName(icon, label);
        return icon;
    }
    private static TaggedPanel Row(string title, string label) {
        var row = new TaggedPanel("group sidebar-item");
        row.Children.Add(new Button { Content = title });
        row.Children.Add(Indicator(label));
        return row;
    }
    private static IntPtr Show(UIElement content) {
        var window = new Window {
            Content = content, Width = 420, Height = 420, Left = -30000, Top = -30000,
            ShowActivated = false, ShowInTaskbar = false, WindowStartupLocation = WindowStartupLocation.Manual
        };
        window.Show();
        return new WindowInteropHelper(window).Handle;
    }
    public static void Start() {
        var thread = new Thread(() => {
            var document = new TaggedPanel("document");
            var sidebar = new TaggedPanel("layout app-shell-left-panel");
            sidebar.Children.Add(Row("Sample current task", "Working"));
            sidebar.Children.Add(Row("Sample current task", "Working"));
            sidebar.Children.Add(Row("Sample waiting task", "Needs user input"));
            sidebar.Children.Add(Row("Unknown task", "Working"));
            document.Children.Add(sidebar);
            document.Children.Add(Row("Outside sidebar", "Working"));
            Modern = Show(document);

            var oldSidebar = new TaggedPanel("legacy-panel");
            oldSidebar.Children.Add(new Button { Content = "View activity" });
            var oldRow = new Button { Content = Indicator("Working") };
            AutomationProperties.SetName(oldRow, "Sample older task");
            oldSidebar.Children.Add(oldRow);
            Legacy = Show(oldSidebar);
            Ready.Set();
            Dispatcher.Run();
        });
        thread.IsBackground = true;
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        if (!Ready.WaitOne(3000)) throw new InvalidOperationException("Could not start UI Automation fixture");
    }
}
"@
[TaskSidebarFixture]::Start()
$windows = @(
    [Windows.Automation.AutomationElement]::FromHandle([TaskSidebarFixture]::Modern)
    [Windows.Automation.AutomationElement]::FromHandle([TaskSidebarFixture]::Legacy)
)
$titles = @('Sample current task', 'Sample waiting task', 'Sample older task', 'Outside sidebar')
ConvertTo-Json -InputObject @(Find-TaskHints $windows $titles) -Compress
""".replace('__SOURCE__', source)
        encoded = base64.b64encode(program.encode('utf-16-le')).decode('ascii')
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-MTA', '-EncodedCommand', encoded],
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
        self.assertCountEqual(json.loads(result.stdout), [
            {'title': 'Sample current task', 'state': 'running'},
            {'title': 'Sample waiting task', 'state': 'needs_input'},
            {'title': 'Sample older task', 'state': 'running'},
        ])
