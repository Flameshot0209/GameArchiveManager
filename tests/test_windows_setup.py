"""Native single-file installer tests without modifying the host registry or app data."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from game_archive_manager.core.portable_bootstrap import inventory
from game_archive_manager.core.portable_distribution import create_portable_distribution
from game_archive_manager.core.windows_setup import build_windows_setup
from test_package_maintenance import version_fixture


@pytest.mark.skipif(os.name != "nt", reason="native Windows setup compiler required")
def test_standalone_setup_verifies_and_refuses_tampering(tmp_path):
    site, interpreter = tmp_path / "site", tmp_path / "python"
    site.mkdir()
    interpreter.mkdir()
    version_fixture(site, "1.0.0")
    (site / "empty").mkdir()
    icon = site / "game_archive_manager/assets/branding/app_icon.ico"
    icon.parent.mkdir(parents=True)
    actual_icon = Path(__file__).resolve().parents[1] / "src/game_archive_manager/assets/branding/app_icon.ico"
    shutil.copyfile(actual_icon, icon)
    (interpreter / "python.exe").write_bytes(b"synthesized fixture, never executed")
    output = tmp_path / "GAM Setup.exe"
    source = tmp_path / "package"
    receipt = create_portable_distribution(source, site, interpreter, "a"*40,
        {"site": inventory(site), "python": inventory(interpreter)},
        development_mode=True, confirmed=True, edition="standard", setup_target=output)
    assert Path(receipt["setup_executable"]) == output
    assert output.is_file()
    # The output must inherit the destination ACL, not the protected ACL
    # of Python's compilation TemporaryDirectory. This catches failures
    # that an elevated --verify-only process would otherwise miss.
    env = dict(os.environ, GAM_SETUP_TEST_PATH=str(output),
               GAM_SETUP_LAUNCHER_PATH=str(source / "GAM.exe"))
    probe = r"""
$ErrorActionPreference = 'Stop'
$a = Get-Acl -LiteralPath $env:GAM_SETUP_TEST_PATH
if ($a.AreAccessRulesProtected) { throw 'Setup file ACL is protected' }
Add-Type -AssemblyName System.Drawing
function IconHash($path) {
    $icon = [System.Drawing.Icon]::ExtractAssociatedIcon($path)
    if ($null -eq $icon) { throw 'No associated icon' }
    $bitmap = $icon.ToBitmap()
    $buffer = New-Object System.IO.MemoryStream
    try {
        $bitmap.Save($buffer, [System.Drawing.Imaging.ImageFormat]::Png)
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { return [Convert]::ToBase64String($sha.ComputeHash($buffer.ToArray())) }
        finally { $sha.Dispose() }
    } finally { $buffer.Dispose(); $bitmap.Dispose(); $icon.Dispose() }
}
if ((IconHash $env:GAM_SETUP_TEST_PATH) -ne (IconHash $env:GAM_SETUP_LAUNCHER_PATH)) {
    throw 'Setup icon differs from approved launcher icon'
}
"""
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", probe],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not list(tmp_path.glob(".gam-setup-publish-*"))
    # The setup must work without the original package or access to its path.
    source.rename(tmp_path / "moved-package")
    env = dict(os.environ, TEMP=str(tmp_path), TMP=str(tmp_path))
    result = subprocess.run([str(output), "--verify-only"], env=env, timeout=60)
    assert result.returncode == 0
    assert not list(tmp_path.glob("GAM-setup-*"))
    damaged = tmp_path / "damaged.exe"
    shutil.copyfile(output, damaged)
    with damaged.open("r+b") as stream:
        stream.seek(-1, 2)
        original = stream.read(1)
        stream.seek(-1, 2)
        stream.write(bytes([original[0] ^ 255]))
    result = subprocess.run([str(damaged), "--verify-only"], env=env, timeout=60)
    assert result.returncode != 0
    assert not list(tmp_path.glob("GAM-setup-*"))
    with pytest.raises(PermissionError):
        build_windows_setup(tmp_path / "moved-package", tmp_path / "denied.exe", receipt["manifest_sha256"])
    with pytest.raises(ValueError):
        build_windows_setup(tmp_path / "moved-package", output, receipt["manifest_sha256"], confirmed=True)


@pytest.mark.skipif(os.name != "nt", reason="native Windows wizard compiler required")
def test_install_wizard_controls_have_readable_explicit_colors(tmp_path):
    # Exercise the real WinForms dialog from the native launcher template,
    # then cancel. No app data, registry, installation or game files touched.
    source = Path(__file__).resolve().parents[1] / "src/game_archive_manager/assets/branding/GamLauncher.cs"
    compiler = next(p for p in (Path(os.environ["WINDIR"]) / "Microsoft.NET" / platform / "v4.0.30319" / "csc.exe"
                                for platform in ("Framework64", "Framework")) if p.is_file())
    code = tmp_path / "Launcher.cs"
    code.write_text(source.read_text(encoding="utf8").replace("__GAM_MANIFEST_SHA__", "a"*64)
                    .replace("__GAM_EDITION__", "standard"), encoding="utf8")
    probe = tmp_path / "WizardProbe.cs"
    probe.write_text(r"""
using System;
using System.Drawing;
using System.Reflection;
using System.Windows.Forms;
class WizardProbe {
    static int buttons=0, fields=0, checks=0;
    static Exception failure;
    static bool existing;
    static int disabledChecks, disabledButtons;
    static double Channel(int r) { double n=r/255.0; return n<=0.04045?n/12.92:Math.Pow((n+0.055)/1.055,2.4); }
    static double L(Color c) { return .2126*Channel(c.R)+.7152*Channel(c.G)+.0722*Channel(c.B); }
    static void Contrast(Control c) {
        double a=L(c.ForeColor), b=L(c.BackColor);
        if ((Math.Max(a,b)+.05)/(Math.Min(a,b)+.05)<4.5)
            throw new Exception("Unreadable control: "+c.Text);
    }
    static void PaintedDisabledText(Control c, Rectangle textArea) {
        using (var image = new Bitmap(c.Width, c.Height)) {
            c.DrawToBitmap(image, c.ClientRectangle);
            double background=L(c.BackColor); int readable=0;
            for(int y=textArea.Top;y<textArea.Bottom;y++)
                for(int x=textArea.Left;x<textArea.Right;x++) {
                    double pixel=L(image.GetPixel(x,y));
                    if((Math.Max(pixel,background)+.05)/(Math.Min(pixel,background)+.05)>=4.5)
                        readable++;
                }
            if(readable<12)throw new Exception("Disabled text not visibly painted: "+c.Text);
        }
    }
    [STAThread] static int Main() {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        bool high=SystemInformation.HighContrast;
        var timer=new System.Windows.Forms.Timer { Interval=100 };
        timer.Tick += (s,e) => {
            if(Application.OpenForms.Count==0)return;
            timer.Stop();
            Form form=Application.OpenForms[0];
            try {
                foreach(Control c in form.Controls){
                    if(c is Button){
                        buttons++;
                        var b=(Button)c;
                        if(!high && (b.UseVisualStyleBackColor || b.FlatStyle!=FlatStyle.Flat))
                            throw new Exception("Button uses ambiguous system color rendering");
                        if(b.Enabled)Contrast(b);
                        else {
                            disabledButtons++;
                            if(!high)PaintedDisabledText(b,new Rectangle(8,4,b.Width-16,b.Height-8));
                        }
                    } else if(c is TextBox){fields++;if(c.Enabled)Contrast(c);}
                    else if(c is CheckBox){
                        checks++;Contrast(c);
                        if(!c.Enabled){
                            disabledChecks++;
                            if(!high)PaintedDisabledText(c,new Rectangle(25,3,c.Width-30,c.Height-6));
                        }
                    }
                }
                if(buttons!=4 || fields!=2 || checks!=2)throw new Exception("Missing wizard controls");
                if(disabledButtons!=1 || disabledChecks!=0)
                    throw new Exception("Unexpected disabled control states");
                CheckBox cloneBox=null;
                foreach(Control c in form.Controls)
                    if(c is CheckBox && (c.Text.StartsWith("Clone library") || c.Text.StartsWith("Merge library")))cloneBox=(CheckBox)c;
                if(cloneBox==null || !cloneBox.Enabled)throw new Exception("Clone/merge choice unavailable");
                cloneBox.Checked=true;
                int enabledFields=0,enabledBrowse=0;
                foreach(Control c in form.Controls){
                    if(c is TextBox && c.Enabled)enabledFields++;
                    if(c is Button && c.Text=="Browse..." && c.Enabled)enabledBrowse++;
                }
                if(enabledFields!=2 || enabledBrowse!=2)throw new Exception("Clone source selection inactive");
                cloneBox.Checked=false;
                if(existing){
                    bool explained=false;
                    foreach(Control c in form.Controls)
                        if(c is Label && c.Text.Contains("selected Portable data is merged"))explained=true;
                    if(!explained)throw new Exception("Missing explanation for protected existing library");
                }
            } catch(Exception ex){failure=ex;}
            finally{form.DialogResult=DialogResult.Cancel;form.Close();}
        };
        var method=typeof(GamLauncher).GetMethod("ChooseInstallLocation", BindingFlags.NonPublic|BindingFlags.Static);
        string data=System.IO.Path.Combine(System.IO.Path.GetTempPath(),Guid.NewGuid().ToString());
        try {
            foreach(bool preserve in new bool[]{false,true}) {
                existing=preserve;
                if(preserve)System.IO.Directory.CreateDirectory(System.IO.Path.Combine(data,"GAM-data"));
                buttons=fields=checks=disabledButtons=disabledChecks=0;
                timer.Start();
                object[] args={System.IO.Path.GetTempPath(),data,null,false,null};
                bool accepted=(bool)method.Invoke(null,args);
                if(failure!=null){Console.Error.WriteLine(failure);return 1;}
                if(accepted || buttons!=4 || fields!=2 || checks!=2)return 2;
            }
        } finally {
            if(System.IO.Directory.Exists(data))System.IO.Directory.Delete(data,true);
        }
        Console.WriteLine("INSTALL_WIZARD_CONTRAST_AND_CANCEL_PASS");
        return 0;
    }
}
""", encoding="utf8")
    exe = tmp_path / "WizardProbe.exe"
    result = subprocess.run([str(compiler), "/nologo", "/target:exe", "/main:WizardProbe",
                             "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
                             "/out:"+str(exe), str(code), str(probe)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "INSTALL_WIZARD_CONTRAST_AND_CANCEL_PASS" in result.stdout
