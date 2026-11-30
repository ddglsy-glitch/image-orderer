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
        private readonly string windowId;
        private readonly string windowRegistrationPath;
        private readonly FileStream windowRegistration;
        private readonly WebView2 view = new WebView2();
        private readonly JavaScriptSerializer json = new JavaScriptSerializer();
        private const int CloseReplyTimeout = 10000;
        private const int CloseSaveTimeout = 20000;
        private enum ClosePhase { Acknowledgement, Save, Choice }
        private readonly Timer closeWatchdog = new Timer();
        private readonly HashSet<CoreWebView2DownloadOperation> zipDownloads =
            new HashSet<CoreWebView2DownloadOperation>();
        private readonly HashSet<string> requestedZipDownloads = new HashSet<string>();
        private CoreWebView2 mainCore;
        private string closeRequest;
        private ClosePhase closePhase;
        private bool closePromptOpen;
        private bool closeApproved;

        public OrderWindow(Uri entryPoint, string profileDirectory, string windowsDirectory = null)
        {
            if (entryPoint.Scheme != "http" || entryPoint.Host != "127.0.0.1" ||
                entryPoint.UserInfo.Length != 0 || entryPoint.AbsolutePath != "/")
                throw new ArgumentException("启动地址必须是本机图序首页");
            entry = entryPoint;
            profile = Path.GetFullPath(profileDirectory);
            Text = "图序 3.4.9 · 独立版";
            Size = new Size(1380, 880);
            MinimumSize = new Size(780, 480);
            StartPosition = FormStartPosition.CenterScreen;
            WindowState = FormWindowState.Maximized;
            view.Dock = DockStyle.Fill;
            Controls.Add(view);
            Shown += Initialize;
            FormClosing += CheckWindowClose;
            FormClosed += (sender, args) => {
                closeWatchdog.Dispose();
                if (windowRegistration != null)
                {
                    windowRegistration.Dispose();
                    try { File.Delete(windowRegistrationPath); }
                    catch (IOException) { }
                    catch (UnauthorizedAccessException) { }
                }
            };
            closeWatchdog.Tick += (sender, args) => {
                if (closeWatchdog.Enabled)
                    CloseCheckUnavailable();
            };
            if (windowsDirectory != null)
            {
                var directory = Directory.CreateDirectory(Path.GetFullPath(windowsDirectory));
                windowId = Guid.NewGuid().ToString("N");
                windowRegistrationPath = Path.Combine(directory.FullName, windowId + ".lock");
                windowRegistration = new FileStream(windowRegistrationPath, FileMode.CreateNew, FileAccess.Write, FileShare.None);
            }
        }

        private bool IsLocal(string url)
        {
            Uri candidate;
            return Uri.TryCreate(url, UriKind.Absolute, out candidate) &&
                candidate.Scheme == entry.Scheme && candidate.Host == entry.Host &&
                candidate.Port == entry.Port && candidate.UserInfo.Length == 0;
        }

        private bool IsHome(string url)
        {
            return IsLocal(url) && new Uri(url).AbsolutePath == "/";
        }

        private void CheckWindowClose(object sender, FormClosingEventArgs args)
        {
            if (closeApproved || (args.CloseReason != CloseReason.UserClosing && args.CloseReason != CloseReason.None))
                return;
            if (closeRequest != null || closePromptOpen)
            {
                args.Cancel = true;
                return;
            }
            var core = mainCore;
            if (core == null || !IsHome(core.Source))
            {
                if (HasOutstandingZipDownload())
                {
                    args.Cancel = true;
                    QueueWindowClose(null, false);
                }
                return;
            }
            args.Cancel = true;

            closeRequest = Guid.NewGuid().ToString("N");
            try
            {
                closePhase = ClosePhase.Acknowledgement;
                PostCloseMessage(core, "glassbox-close-request", closeRequest);
                closeWatchdog.Interval = CloseReplyTimeout;
                closeWatchdog.Start();
            }
            catch (Exception)
            {
                CloseCheckUnavailable();
            }
        }

        private void PostCloseMessage(CoreWebView2 core, string kind, string request)
        {
            core.PostWebMessageAsJson(json.Serialize(new { kind, request_id = request }));
        }

        private void CloseCheckUnavailable()
        {
            closeWatchdog.Stop();
            var request = closeRequest;
            closeRequest = null;
            CancelPageClose(request);
            QueueWindowClose(null, true);
        }

        private void CancelPageClose(string request)
        {
            try
            {
                var core = mainCore;
                if (request != null && core != null && IsHome(core.Source))
                    PostCloseMessage(core, "glassbox-close-canceled", request);
            }
            catch (Exception) { }
        }

        private void QueueWindowClose(string request, bool saveUnconfirmed)
        {
            closePromptOpen = true;
            BeginInvoke(new Action(() => {
                try
                {
                    var warning = new List<string>();
                    if (saveUnconfirmed)
                        warning.Add("页面暂时没有响应。关闭窗口可能丢失尚未保存的排图。");
                    if (HasOutstandingZipDownload())
                        warning.Add("本窗口有 ZIP 正在下载或等待校验。关闭窗口可能中断下载。");
                    if (warning.Count > 0 && MessageBox.Show(this, String.Join("\n", warning) + "\n\n仍要关闭窗口吗？",
                            "图序窗口", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                            MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                    {
                        CancelPageClose(request);
                        return;
                    }
                    closeApproved = true;
                    Close();
                }
                finally { closePromptOpen = false; }
            }));
        }

        private void ReceiveCloseReply(object kind, Dictionary<string, object> message)
        {
            object request;
            if (closeRequest == null || !message.TryGetValue("request_id", out request) ||
                !Object.Equals(request, closeRequest))
                return;
            if (Object.Equals(kind, "glassbox-close-started"))
            {
                if (closePhase == ClosePhase.Acknowledgement)
                {
                    closePhase = ClosePhase.Save;
                    closeWatchdog.Stop();
                    closeWatchdog.Interval = CloseSaveTimeout;
                    closeWatchdog.Start();
                }
                return;
            }
            if (Object.Equals(kind, "glassbox-close-choice"))
            {
                if (closePhase == ClosePhase.Save)
                {
                    closePhase = ClosePhase.Choice;
                    closeWatchdog.Stop();
                }
                return;
            }

            closeWatchdog.Stop();
            var pageRequest = closeRequest;
            closeRequest = null;
            object approved;
            if (message.TryGetValue("approved", out approved) && Object.Equals(approved, true))
                QueueWindowClose(pageRequest, false);
        }

        private void TrackZipDownload(object sender, CoreWebView2DownloadStartingEventArgs args)
        {
            var download = args.DownloadOperation;
            if (!IsLocal(download.Uri) || !new Uri(download.Uri).AbsolutePath.StartsWith("/api/download/", StringComparison.Ordinal))
                return;
            zipDownloads.Add(download);
            foreach (var parameter in new Uri(download.Uri).Query.TrimStart('?').Split('&'))
                if (parameter.StartsWith("request=", StringComparison.Ordinal))
                    requestedZipDownloads.Remove(parameter.Substring("request=".Length));
            EventHandler<object> update = null;
            update = (operation, eventArgs) => {
                if (download.State == CoreWebView2DownloadState.InProgress ||
                    (download.State == CoreWebView2DownloadState.Interrupted && download.CanResume))
                    return;
                download.StateChanged -= update;
                zipDownloads.Remove(download);
            };
            download.StateChanged += update;
            update(download, null);
        }

        private bool HasOutstandingZipDownload()
        {
            if (requestedZipDownloads.Count > 0)
                return true;
            foreach (var download in zipDownloads)
                if (download.State == CoreWebView2DownloadState.InProgress)
                    return true;
            return false;
        }

        private async void Initialize(object sender, EventArgs args)
        {
            try
            {
                var options = new CoreWebView2EnvironmentOptions("--disable-background-networking");
                var environment = await CoreWebView2Environment.CreateAsync(null, profile, options);
                await view.EnsureCoreWebView2Async(environment);
                var core = view.CoreWebView2;
                mainCore = core;
                core.Settings.AreDevToolsEnabled = false;
                core.Settings.AreHostObjectsAllowed = false;
                core.Settings.AreDefaultContextMenusEnabled = false;
                core.Settings.IsWebMessageEnabled = true;
                core.Settings.IsPasswordAutosaveEnabled = false;
                core.Settings.IsGeneralAutofillEnabled = false;
                core.DownloadStarting += TrackZipDownload;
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
                if (windowId != null)
                    await core.AddScriptToExecuteOnDocumentCreatedAsync("window.GLASSBOX_WINDOW_ID = " + json.Serialize(windowId) + ";");
                core.Navigate(entry.AbsoluteUri);
            }
            catch (Exception ex)
            {
                MessageBox.Show(this, ex.Message, "图序窗口启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                closeApproved = true;
                Close();
            }
        }

        public void AttachDropBridge(CoreWebView2 core)
        {
            core.WebMessageReceived += (sender, args) => HandleDropMessage(core, args);
        }

        private void HandleDropMessage(CoreWebView2 core, CoreWebView2WebMessageReceivedEventArgs args)
        {
            if (!IsHome(args.Source) || !IsHome(core.Source))
                return;
            try
            {
                var message = json.DeserializeObject(args.WebMessageAsJson) as Dictionary<string, object>;
                object kind;
                if (message == null || !message.TryGetValue("kind", out kind))
                    return;
                if (Object.Equals(kind, "glassbox-zip-requested") || Object.Equals(kind, "glassbox-zip-failed"))
                {
                    object value;
                    Guid id;
                    if (ReferenceEquals(core, mainCore) && message.TryGetValue("request_id", out value) &&
                        Guid.TryParseExact(value as string, "N", out id))
                    {
                        if (Object.Equals(kind, "glassbox-zip-requested")) requestedZipDownloads.Add(id.ToString("N"));
                        else requestedZipDownloads.Remove(id.ToString("N"));
                    }
                    return;
                }
                if (Object.Equals(kind, "glassbox-close-started") || Object.Equals(kind, "glassbox-close-choice") ||
                    Object.Equals(kind, "glassbox-close-result"))
                {
                    if (ReferenceEquals(core, mainCore))
                        ReceiveCloseReply(kind, message);
                    return;
                }
                if (!Object.Equals(kind, "glassbox-drop"))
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
                if (args.Length != 2 && args.Length != 3) throw new ArgumentException("请通过“启动图序”打开专用窗口");
                SetProcessDpiAwarenessContext(new IntPtr(-4));
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                using (var form = new OrderWindow(new Uri(args[0]), args[1], args.Length == 3 ? args[2] : null))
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
