# Read only known task titles and fixed native state labels. Never open views.
[CmdletBinding()]
param([int]$TargetProcessId = 0)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Send-Result($value) {
    $json = $value | ConvertTo-Json -Depth 5 -Compress
    [regex]::Replace($json, '[^\x00-\x7F]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
}
function New-TaskNameCondition([string[]]$Names) {
    $conditions = [Windows.Automation.Condition[]]@(
        foreach ($name in $Names) {
            [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, $name)
        }
    )
    if ($conditions.Count -eq 1) { return $conditions[0] }
    return [Windows.Automation.OrCondition]::new($conditions)
}

function Test-InSidebarPanel($Row, $Walker) {
    $ancestor = $Walker.GetParent($Row)
    for ($depth = 0; $depth -lt 16 -and $null -ne $ancestor; $depth++) {
        $current = $ancestor.Current
        if ($current.ControlType -eq [Windows.Automation.ControlType]::Window) { break }
        if ($current.ClassName -cmatch '(^|\s)app-shell-left-panel(\s|$)') { return $true }
        $ancestor = $Walker.GetParent($ancestor)
    }
    return $false
}

function Find-TaskHints($Windows, [string[]]$Titles) {
    $descendants = [Windows.Automation.TreeScope]::Descendants
    $children = [Windows.Automation.TreeScope]::Children
    $walker = [Windows.Automation.TreeWalker]::ControlViewWalker
    $buttonType = [Windows.Automation.PropertyCondition]::new(
        [Windows.Automation.AutomationElement]::ControlTypeProperty, [Windows.Automation.ControlType]::Button)
    $titleCondition = [Windows.Automation.AndCondition]::new($buttonType, (New-TaskNameCondition $Titles))
    $labels = @(
        @{name=(-join [char[]]@(0x7B49,0x5F85,0x6279,0x51C6));state='needs_input'},
        @{name=(-join [char[]]@(0x9700,0x8981,0x7528,0x6237,0x8F93,0x5165));state='needs_input'},
        @{name='Waiting for approval';state='needs_input'},
        @{name='Needs user input';state='needs_input'},
        @{name=(-join [char[]]@(0x804A,0x5929,0x53D1,0x751F,0x7CFB,0x7EDF,0x9519,0x8BEF));state='failed'},
        @{name=(-join [char[]]@(0x5904,0x7406,0x4E2D));state='running'},
        @{name='Working';state='running'}
    )
    $statusCondition = New-TaskNameCondition $labels.name
    $activityCondition = New-TaskNameCondition @((-join [char[]]@(0x67E5,0x770B,0x6D3B,0x52A8)), 'View activity')
    $states = [System.Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    foreach ($label in $labels) { $states.Add($label.name, $label.state) }
    $hints = @(
        foreach ($window in $Windows) {
            # Current sidebar rows have separate title buttons and status icons.
            # The optional activity filter control may be absent.
            foreach ($indicator in $window.FindAll($descendants, $statusCondition)) {
                $row = $walker.GetParent($indicator)
                if ($null -eq $row -or $row.Current.ClassName -cnotmatch '(^|\s)sidebar-item(\s|$)') { continue }
                $buttons = $row.FindAll($children, $titleCondition)
                if ($buttons.Count -ne 1 -or -not (Test-InSidebarPanel $row $walker)) { continue }
                $title = $buttons[0].Current.Name
                $label = $indicator.Current.Name
                if ($title -cin $Titles -and $title -cne $label -and $states.ContainsKey($label)) {
                    [pscustomobject]@{title=$title;state=$states[$label]}
                }
            }

            # Older builds placed the fixed status label inside the title button.
            $activityButton = $window.FindFirst($descendants, $activityCondition)
            if ($null -eq $activityButton) { continue }
            $sidebar = $walker.GetParent($activityButton)
            if ($null -eq $sidebar) { continue }
            foreach ($button in $sidebar.FindAll($descendants, $titleCondition)) {
                $title = $button.Current.Name
                if ($title -cnotin $Titles) { continue }
                foreach ($label in $labels) {
                    if ($title -ceq $label.name) { continue }
                    $name = New-TaskNameCondition $label.name
                    if ($null -ne $button.FindFirst($descendants, $name)) {
                        [pscustomobject]@{title=$title;state=$label.state}
                        break
                    }
                }
            }
        }
    )
    # The same chat can appear in both sidebar lists. Collapse repeated
    # observations, but leave contradictory states for the caller to reject.
    $hints | Select-Object title,state -Unique
}

try {
    if ($TargetProcessId -le 0) { throw 'Invalid process' }
    $query = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $titles = @($query.titles | Where-Object { $_ -is [string] -and $_.Length -gt 0 -and $_.Length -le 160 } | Select-Object -Unique -First 128)
    if ($titles.Count -eq 0) { Send-Result @{available=$true;hints=@()}; exit 0 }
    $process = Get-Process -Id $TargetProcessId -ErrorAction Stop
    if ($process.Path -notmatch '\\OpenAI\.Codex_[^\\]+\\app\\ChatGPT\.exe$') { throw 'Wrong application' }
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    $root = [Windows.Automation.AutomationElement]::RootElement
    $pidCondition = [Windows.Automation.PropertyCondition]::new(
        [Windows.Automation.AutomationElement]::ProcessIdProperty, $TargetProcessId)
    $windows = $root.FindAll([Windows.Automation.TreeScope]::Children, $pidCondition)
    Send-Result @{available=$true;hints=@(Find-TaskHints $windows $titles)}
} catch {
    Send-Result @{available=$false;reason=$_.Exception.GetType().Name;hints=@()}
}
