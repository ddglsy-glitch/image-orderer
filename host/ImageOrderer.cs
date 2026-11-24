using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace GlassBox.ImageOrderer
{
    public sealed class OrderWindow : Form
    {
        private readonly Uri entry;
        private readonly string profile;
        private readonly WebView2 view = new WebView2();
        private readonly JavaScriptSerializer json = new JavaScriptSerializer();

        public OrderWindow(Uri entryPoint, string profileDirectory)
        {
            if (entryPoint.Scheme != "http" || entryPoint.Host != "127.0.0.1" ||
                entryPoint.UserInfo.Length != 0 || entryPoint.AbsolutePath != "/")
                throw new ArgumentException("启动地址必须是本机图序首页");
            entry = entryPoint;
            profile = Path.GetFullPath(profileDirectory);
            Text = "图序 3.4.8 · 独立版";
            Size = new Size(1380, 880);
            MinimumSize = new Size(780, 480);
            StartPosition = FormStartPosition.CenterScreen;
            WindowState = FormWindowState.Maximized;
            view.Dock = DockStyle.Fill;
            Controls.Add(view);
            Shown += Initialize;
        }

        private bool IsLocal(string url)
        {
            Uri candidate;
            return Uri.TryCreate(url, UriKind.Absolute, out candidate) &&
                candidate.Scheme == entry.Scheme && candidate.Host == entry.Host &&
                candidate.Port == entry.Port && candidate.UserInfo.Length == 0;
        }

        private async void Initialize(object sender, EventArgs args)
        {
            try
            {
                var options = new CoreWebView2EnvironmentOptions("--disable-background-networking");
                var environment = await CoreWebView2Environment.CreateAsync(null, profile, options);
                await view.EnsureCoreWebView2Async(environment);
                var core = view.CoreWebView2;
                core.Settings.AreDevToolsEnabled = false;
                core.Settings.AreHostObjectsAllowed = false;
                core.Settings.AreDefaultContextMenusEnabled = false;
                core.Settings.IsWebMessageEnabled = true;
                core.Settings.IsPasswordAutosaveEnabled = false;
                core.Settings.IsGeneralAutofillEnabled = false;
                core.NavigationStarting += (s, e) => {
                    if (!IsLocal(e.Uri) && !e.Uri.StartsWith("blob:" + entry.GetLeftPart(UriPartial.Authority) + "/", StringComparison.Ordinal))
                        e.Cancel = true;
                };
                core.FrameNavigationStarting += (s, e) => e.Cancel = true;
                core.NewWindowRequested += (s, e) => e.Handled = true;
                core.PermissionRequested += (s, e) => e.State = CoreWebView2PermissionState.Deny;
                core.LaunchingExternalUriScheme += (s, e) => e.Cancel = true;
                core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All);
                core.WebResourceRequested += (s, e) => {
                    if ((e.Request.Uri.StartsWith("http:", StringComparison.OrdinalIgnoreCase) ||
                         e.Request.Uri.StartsWith("https:", StringComparison.OrdinalIgnoreCase)) && !IsLocal(e.Request.Uri))
                        e.Response = environment.CreateWebResourceResponse(null, 403, "Blocked", "");
                };
                AttachDropBridge(core);
                core.Navigate(entry.AbsoluteUri);
            }
            catch (Exception ex)
            {
                MessageBox.Show(this, ex.Message, "图序窗口启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                Close();
            }
        }

        public void AttachDropBridge(CoreWebView2 core)
        {
            core.WebMessageReceived += (sender, args) => HandleDropMessage(core, args);
        }

        private void HandleDropMessage(CoreWebView2 core, CoreWebView2WebMessageReceivedEventArgs args)
        {
            if (!IsLocal(args.Source) || new Uri(args.Source).AbsolutePath != "/" ||
                !IsLocal(core.Source) || new Uri(core.Source).AbsolutePath != "/")
                return;
            try
            {
                var message = json.DeserializeObject(args.WebMessageAsJson) as Dictionary<string, object>;
                object kind;
                if (message == null || !message.TryGetValue("kind", out kind) || !Object.Equals(kind, "glassbox-drop"))
                    return;
                var paths = new List<string>();
                foreach (var item in args.AdditionalObjects)
                {
                    var file = item as CoreWebView2File;
                    if (file == null || String.IsNullOrWhiteSpace(file.Path) || !Path.IsPathRooted(file.Path))
                        throw new IOException("请从 Windows 资源管理器拖入实际的本地文件夹或图片");
                    var path = Path.GetFullPath(file.Path);
                    if (path.StartsWith(@"\\", StringComparison.Ordinal) || (!File.Exists(path) && !Directory.Exists(path)))
                        throw new IOException("拖入的项目不是可读取的本机文件或目录");
                    paths.Add(path);
                }
                if (paths.Count == 0)
                    throw new IOException("没有接收到可读取的本地路径，请重新拖入或选择目录");
                core.PostWebMessageAsJson(json.Serialize(new {kind = "glassbox-paths", paths = paths}));
            }
            catch (Exception ex)
            {
                core.PostWebMessageAsJson(json.Serialize(new {kind = "glassbox-drop-error", error = ex.Message}));
            }
        }
    }

    internal static class Program
    {
        [System.Runtime.InteropServices.DllImport("user32.dll")]
        private static extern bool SetProcessDpiAwarenessContext(IntPtr context);

        [STAThread]
        private static int Main(string[] args)
        {
            try
            {
                if (args.Length != 2) throw new ArgumentException("请通过“启动图序”打开专用窗口");
                SetProcessDpiAwarenessContext(new IntPtr(-4));
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                using (var form = new OrderWindow(new Uri(args[0]), args[1]))
                    Application.Run(form);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(ex.Message, "图序启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 2;
            }
        }
    }
}
