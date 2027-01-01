// Compiled as a Windows GUI launcher using the exact reviewed GAM icon.
// The embedded digest is supplied only by the qualification packager.
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows.Forms;

internal static class GamLauncher
{
    private const string Manifest = "__GAM_MANIFEST_SHA__";
    private const string Edition = "__GAM_EDITION__";
    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    private static extern int SetCurrentProcessExplicitAppUserModelID(string appId);

    private static string Quote(string value)
    {
        // Windows paths cannot contain quotation marks; double trailing
        // backslashes so the terminating quotation remains unambiguous.
        return "\"" + value.TrimEnd('\\') + (value.EndsWith("\\") ? "\\\\" : "") + "\"";
    }

    // WinForms visual styles can otherwise paint black system text over
    // the inherited dark form background. Specify the complete palette.
    private static void StyleWizardButton(Button button, bool highContrast)
    {
        if (highContrast)
        {
            button.BackColor = SystemColors.Control;
            button.ForeColor = SystemColors.ControlText;
            button.UseVisualStyleBackColor = true;
            return;
        }
        button.FlatStyle = FlatStyle.Flat;
        button.UseVisualStyleBackColor = false;
        button.BackColor = Color.FromArgb(35, 58, 85);
        button.ForeColor = Color.FromArgb(239, 244, 253);
        button.FlatAppearance.BorderColor = Color.FromArgb(87, 118, 155);
        button.FlatAppearance.MouseOverBackColor = Color.FromArgb(47, 78, 112);
        button.FlatAppearance.MouseDownBackColor = Color.FromArgb(28, 48, 73);
    }

    // WinForms ignores ForeColor when a themed control is disabled. Paint
    // disabled text explicitly while preserving the native enabled behavior,
    // accessibility state, and system high-contrast palette.
    private static readonly Color DisabledWizardText = Color.FromArgb(179, 196, 217);

    private sealed class WizardButton : Button
    {
        protected override void OnPaint(PaintEventArgs e)
        {
            if (Enabled || SystemInformation.HighContrast) { base.OnPaint(e); return; }
            using (SolidBrush background = new SolidBrush(BackColor))
            using (Pen border = new Pen(FlatAppearance.BorderColor))
            {
                e.Graphics.FillRectangle(background, ClientRectangle);
                e.Graphics.DrawRectangle(border, 0, 0, Width - 1, Height - 1);
            }
            TextRenderer.DrawText(e.Graphics, Text, Font, ClientRectangle, DisabledWizardText,
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter |
                TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix | TextFormatFlags.EndEllipsis);
        }
    }

    private sealed class WizardCheckBox : CheckBox
    {
        protected override void OnPaint(PaintEventArgs e)
        {
            if (Enabled || SystemInformation.HighContrast) { base.OnPaint(e); return; }
            using (SolidBrush background = new SolidBrush(BackColor))
                e.Graphics.FillRectangle(background, ClientRectangle);
            var state = Checked
                ? System.Windows.Forms.VisualStyles.CheckBoxState.CheckedDisabled
                : System.Windows.Forms.VisualStyles.CheckBoxState.UncheckedDisabled;
            Size glyph = CheckBoxRenderer.GetGlyphSize(e.Graphics, state);
            CheckBoxRenderer.DrawCheckBox(e.Graphics,
                new Point(0, (Height - glyph.Height) / 2), state);
            int left = glyph.Width + 5;
            TextRenderer.DrawText(e.Graphics, Text, Font,
                new Rectangle(left, 0, Math.Max(0, Width - left), Height),
                DisabledWizardText, TextFormatFlags.Left | TextFormatFlags.VerticalCenter |
                TextFormatFlags.SingleLine | TextFormatFlags.NoPrefix | TextFormatFlags.EndEllipsis);
        }
    }

    private static bool ChooseInstallLocation(string programs, string data, out string target, out bool launchAfter, out string cloneSource)
    {
        target = null;
        launchAfter = false;
        cloneSource = null;
        using (Form wizard = new Form())
        {
            wizard.Text = "Game Archive Manager Setup";
            wizard.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            wizard.StartPosition = FormStartPosition.CenterScreen;
            wizard.FormBorderStyle = FormBorderStyle.FixedDialog;
            wizard.MinimizeBox = false;
            wizard.MaximizeBox = false;
            wizard.ClientSize = new Size(610, 397);
            bool highContrast = SystemInformation.HighContrast;
            wizard.BackColor = highContrast ? SystemColors.Window : Color.FromArgb(25, 30, 37);
            wizard.ForeColor = highContrast ? SystemColors.WindowText : Color.FromArgb(239, 244, 253);
            Label title = new Label { Text = "Install Game Archive Manager", Location = new Point(20, 20),
                Size = new Size(565, 31), Font = new Font("Segoe UI", 15, FontStyle.Bold) };
            Label info = new Label { Text = "Choose a new installation folder. Setup creates Start menu and uninstall shortcuts for your Windows account. Existing library data and game files are not changed.",
                Location = new Point(20, 62), Size = new Size(565, 54) };
            Label pathLabel = new Label { Text = "Installation location", Location = new Point(20, 120), Size = new Size(565, 20) };
            TextBox location = new TextBox { Text = Path.Combine(programs, "Game Archive Manager"),
                Location = new Point(20, 145), Width = 466, Anchor = AnchorStyles.Left | AnchorStyles.Right,
                BackColor = highContrast ? SystemColors.Window : Color.FromArgb(37, 51, 74),
                ForeColor = highContrast ? SystemColors.WindowText : Color.FromArgb(239, 244, 253) };
            Button browse = new Button { Text = "Browse...", Location = new Point(494, 142), Size = new Size(91, 28) };
            bool existingData = Directory.Exists(Path.Combine(data, "GAM-data")) || File.Exists(Path.Combine(data, "GAM-data"));
            Label library = new Label { Text = existingData ? "Existing Standard library is preserved; selected Portable data is merged." : "Initial library: empty unless a Portable library is selected.",
                Location = new Point(20, 182), Size = new Size(565, 22) };
            CheckBox clone = new WizardCheckBox { Text = existingData ? "Merge library and artwork from a closed Portable GAM" : "Clone library and artwork from a closed Portable GAM",
                Location = new Point(20, 207), Size = new Size(565, 25) };
            TextBox sourcePath = new TextBox { Location = new Point(20, 238), Width = 466, ReadOnly = true, Enabled = false,
                BackColor = location.BackColor, ForeColor = location.ForeColor };
            Button sourceBrowse = new WizardButton { Text = "Browse...", Location = new Point(494, 235), Size = new Size(91, 28), Enabled = false };
            Label cloneNote = new Label { Text = "Conflicting records stop the merge. Game files, jobs and computer settings are not copied. Close the source app first.",
                Location = new Point(20, 267), Size = new Size(565, 37) };
            clone.CheckedChanged += (sender, e) => { sourcePath.Enabled = clone.Checked; sourceBrowse.Enabled = clone.Checked; };
            sourceBrowse.Click += (sender, e) => {
                using (FolderBrowserDialog dialog = new FolderBrowserDialog()) {
                    dialog.Description = "Select the Portable GAM folder that contains GAM-data.";
                    dialog.ShowNewFolderButton = false;
                    if (dialog.ShowDialog(wizard) == DialogResult.OK) sourcePath.Text = dialog.SelectedPath;
                }
            };
            CheckBox launch = new CheckBox { Text = "Open Game Archive Manager after installation", Checked = true,
                Location = new Point(20, 308), Size = new Size(565, 27) };
            Button install = new Button { Text = "Install", Location = new Point(396, 350), Size = new Size(91, 30) };
            Button cancel = new Button { Text = "Cancel", DialogResult = DialogResult.Cancel, Location = new Point(494, 350),
                Size = new Size(91, 30) };
            foreach (Button button in new Button[] { browse, sourceBrowse, install, cancel })
                StyleWizardButton(button, highContrast);
            launch.ForeColor = wizard.ForeColor;
            clone.ForeColor = wizard.ForeColor;
            wizard.Controls.AddRange(new Control[] { title, info, pathLabel, location, browse, library, clone, sourcePath, sourceBrowse, cloneNote, launch, install, cancel });
            wizard.AcceptButton = install;
            wizard.CancelButton = cancel;
            browse.Click += (sender, e) => {
                using (FolderBrowserDialog dialog = new FolderBrowserDialog())
                {
                    dialog.Description = "Select the existing parent folder for the new Game Archive Manager folder.";
                    dialog.ShowNewFolderButton = false;
                    if (Directory.Exists(programs)) dialog.SelectedPath = programs;
                    if (dialog.ShowDialog(wizard) == DialogResult.OK)
                        location.Text = Path.Combine(dialog.SelectedPath, "Game Archive Manager");
                }
            };
            string selected = null;
            string selectedSource = null;
            install.Click += (sender, e) => {
                try
                {
                    if (!Path.IsPathRooted(location.Text.Trim()))
                        throw new IOException("Choose an absolute installation location.");
                    string candidate = Path.GetFullPath(location.Text.Trim()).TrimEnd('\\');
                    if (candidate.Length < 4 || Directory.Exists(candidate) || File.Exists(candidate))
                        throw new IOException("Choose a new, unused installation folder. To upgrade an installed GAM, use its authenticated update feature.");
                    string parent = Path.GetDirectoryName(candidate);
                    if (String.Equals(parent, programs, StringComparison.OrdinalIgnoreCase))
                        Directory.CreateDirectory(programs);
                    if (!Directory.Exists(parent))
                        throw new IOException("The parent folder must already exist.");
                    if (clone.Checked) {
                        if (!Path.IsPathRooted(sourcePath.Text) || !File.Exists(Path.Combine(sourcePath.Text, "GAM-data", "layout.json")))
                            throw new IOException("Choose a Portable GAM folder containing its initialized library.");
                        selectedSource = Path.GetFullPath(sourcePath.Text);
                    }
                    selected = candidate;
                    wizard.DialogResult = DialogResult.OK;
                    wizard.Close();
                }
                catch (Exception ex) { MessageBox.Show(wizard, ex.Message, "Choose installation location",
                    MessageBoxButtons.OK, MessageBoxIcon.Warning); }
            };
            if (wizard.ShowDialog() != DialogResult.OK) return false;
            target = selected;
            launchAfter = launch.Checked;
            cloneSource = selectedSource;
            return true;
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        bool smoke = args.Length == 1 && args[0] == "--smoke";
        bool uninstall = Edition == "standard" && args.Length == 1 && args[0] == "--uninstall";
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string installTarget = null;
        string cloneSource = null;
        bool launchAfterInstall = false;
        bool install = Edition == "standard" && ((args.Length == 1 && args[0] == "--install") ||
            (args.Length == 0 && !File.Exists(Path.Combine(root, "GAM-install.json"))));
        if (args.Length != 0 && !smoke && !install && !uninstall) return 2;
        if (!smoke)
        {
            SetCurrentProcessExplicitAppUserModelID("GameArchiveManager.Desktop");
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
        }
        string child = Path.Combine(root, @"app\python\python.exe");
        string script = Path.Combine(root, "Launch-GAM.py");
        string flags = " -I -S -B " + Quote(script) + " --manifest-sha " + Manifest;
        if (Edition == "standard")
        {
            // Qualification smoke must never select a real profile implicitly.
            if (smoke) return 2;
            string data = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                                       "Game Archive Manager");
            flags += " --standard-data " + Quote(data);
            if (install)
            {
                string programs = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs");
                if (!ChooseInstallLocation(programs, data, out installTarget, out launchAfterInstall, out cloneSource)) return 0;
                flags += " --standard-install " + Quote(installTarget);
                if (cloneSource != null) flags += " --clone-portable-data " + Quote(cloneSource);
            }
            else if (uninstall)
            {
                DialogResult choice = MessageBox.Show(
                    "Remove Game Archive Manager?\r\n\r\nYes: remove the app and its application data.\r\nNo: remove the app only, keeping the library and settings.\r\nCancel: keep everything.\r\n\r\nYour game collection is never removed.",
                    "Game Archive Manager Uninstall", MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question);
                if (choice == DialogResult.Cancel) return 0;
                flags += " --standard-uninstall";
                if (choice == DialogResult.Yes)
                {
                    if (MessageBox.Show("Permanently remove application library records, settings, artwork and queue history? Existing game files are preserved.",
                        "Confirm separate data removal", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) != DialogResult.Yes)
                        return 0;
                    flags += " --remove-data";
                }
            }
            else Directory.CreateDirectory(data);
        }
        if (smoke) flags += " --smoke";
        ProcessStartInfo start = new ProcessStartInfo(child, flags.TrimStart());
        start.WorkingDirectory = root;
        start.UseShellExecute = false;
        start.CreateNoWindow = true;
        start.EnvironmentVariables["GAM_NATIVE_LAUNCHER"] = Application.ExecutablePath;
        if (smoke)
        {
            try { using (Process p = Process.Start(start)) { p.WaitForExit(); return p.ExitCode; } }
            catch { return 1; }
        }
        start.RedirectStandardOutput = true;
        start.RedirectStandardError = true;
        using (Form form = new Form())
        using (Process process = new Process())
        {
            form.Text = install ? "Game Archive Manager Setup" : "Game Archive Manager";
            form.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            form.ClientSize = new Size(460, 118);
            form.StartPosition = FormStartPosition.CenterScreen;
            form.FormBorderStyle = FormBorderStyle.FixedDialog;
            form.MaximizeBox = false;
            form.MinimizeBox = false;
            form.ControlBox = false;
            form.BackColor = Color.FromArgb(25, 30, 37);
            Label label = new Label();
            label.ForeColor = Color.White;
            label.Location = new Point(20, 16);
            label.Size = new Size(420, 44);
            label.Text = "Checking application runtime integrity...";
            ProgressBar progress = new ProgressBar();
            progress.Location = new Point(20, 72);
            progress.Size = new Size(420, 20);
            progress.Style = ProgressBarStyle.Marquee;
            form.Controls.Add(label);
            form.Controls.Add(progress);
            string error = "";
            bool ready = false, exiting = false;
            process.StartInfo = start;
            process.EnableRaisingEvents = true;
            process.OutputDataReceived += (sender, e) => {
                string line = e.Data;
                if (line == null) return;
                try { form.BeginInvoke(new Action(() => {
                    if (line.StartsWith("GAM-VERIFY "))
                    {
                        string[] parts = line.Split(' ');
                        if (parts.Length == 4)
                            label.Text = "Verifying " + (parts[1] == "site" ? "application files" : "Python runtime")
                                + "\r\nFiles: " + parts[2] + "   Bytes: " + parts[3];
                    }
                    else if (line.StartsWith("GAM-VERIFIED"))
                        label.Text = install ? "Runtime verified. Preparing installation..." : "Runtime verified. Opening workspace...";
                    else if (line == "GAM-READY") { ready = true; form.Hide(); }
                    else if (line == "GAM-INSTALLING")
                        label.Text = "Copying and verifying application files; registering shortcuts...";
                    else if (line == "GAM-INSTALLED")
                        label.Text = "Installation and Windows registration complete.";
                })); } catch (InvalidOperationException) {}
            };
            process.ErrorDataReceived += (sender, e) => {
                if (e.Data != null) lock (process) {
                    if (error.Length < 3000) error += e.Data + "\r\n";
                }
            };
            int code = 1;
            process.Exited += (sender, e) => {
                try { form.BeginInvoke(new Action(() => {
                    exiting = true;
                    code = process.ExitCode;
                    if (code != 0 && !ready)
                    {
                        string details;
                        lock (process) details = error;
                        MessageBox.Show(form, "GAM could not start.\r\n" + details, "Game Archive Manager",
                                        MessageBoxButtons.OK, MessageBoxIcon.Error);
                    }
                    if (code == 0 && install)
                    {
                        MessageBox.Show(form, "Installation complete. Game Archive Manager is available in the Start menu and Windows Installed Apps.",
                            "Game Archive Manager Setup", MessageBoxButtons.OK, MessageBoxIcon.Information);
                        if (launchAfterInstall)
                        {
                            try
                            {
                                string installed = Path.Combine(installTarget, "GAM.exe");
                                Process.Start(new ProcessStartInfo(installed) { WorkingDirectory = installTarget, UseShellExecute = false });
                            }
                            catch (Exception ex)
                            {
                                MessageBox.Show(form, "Installed successfully, but automatic launch failed. Open GAM from the Start menu. " + ex.Message,
                                    "Game Archive Manager Setup", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                            }
                        }
                    }
                    form.Close();
                })); } catch (InvalidOperationException) {}
            };
            form.FormClosing += (sender, e) => { if (!exiting) e.Cancel = true; };
            form.Shown += (sender, e) => {
                try { process.Start(); process.BeginOutputReadLine(); process.BeginErrorReadLine(); }
                catch (Exception ex) {
                    exiting = true;
                    MessageBox.Show(form, ex.Message, "Game Archive Manager", MessageBoxButtons.OK, MessageBoxIcon.Error);
                    form.Close();
                }
            };
            Application.Run(form);
            return code;
        }
    }
}
