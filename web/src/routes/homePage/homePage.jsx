import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import "./homePage.scss";
import { AuthContext } from "../../context/AuthContext";
import idmServiceApi from "../../lib/api";

const FILTERS = [
  { id: "all", label: "全部" },
  { id: "active", label: "进行中" },
  { id: "paused", label: "已暂停" },
  { id: "done", label: "已完成" },
  { id: "failed", label: "失败" },
];

function parseMeta(task) {
  try {
    const meta = JSON.parse(task.metadata || "{}");
    return meta && typeof meta === "object" ? meta : {};
  } catch {
    return {};
  }
}

function displayName(task, meta) {
  if (typeof meta["remote-name"] === "string" && meta["remote-name"]) {
    return meta["remote-name"];
  }
  try {
    const parsed = new URL(task.url);
    const host = parsed.hostname.toLowerCase().replace(/^www\./, "");
    if (host === "youtu.be") {
      const id = parsed.pathname.split("/").filter(Boolean)[0];
      if (id) return id;
    }
    if (host === "youtube.com" || host.endsWith(".youtube.com")) {
      const id = parsed.searchParams.get("v");
      if (id) return id;
    }
    const base = parsed.pathname.split("/").filter(Boolean).pop();
    return decodeURIComponent(base || task.url);
  } catch {
    return task.url;
  }
}

function formatBytes(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let size = n / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(size >= 10 ? 0 : 1)} ${units[unit]}`;
}

function formatSpeed(bps) {
  const n = Number(bps);
  if (!Number.isFinite(n) || n <= 0) return "—";
  return `${formatBytes(n)}/s`;
}

function formatEta(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 60) return `${Math.ceil(n)} 秒`;
  const minutes = Math.floor(n / 60);
  const rest = Math.ceil(n % 60);
  if (minutes < 60) return `${minutes} 分 ${rest} 秒`;
  return `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

function statusOf(task) {
  const raw = task.downloadStatus;
  if (raw === 5 || raw === "5" || raw === "Paused") return "Paused";
  return raw || "Pending";
}

function matchesFilter(task, filter) {
  const status = statusOf(task);
  if (filter === "active") return status === "Pending" || status === "Downloading";
  if (filter === "paused") return status === "Paused";
  if (filter === "done") return status === "Success";
  if (filter === "failed") return status === "Failed";
  return true;
}

function knownTotal(meta) {
  const total = Number(meta.total || meta.size);
  return Number.isFinite(total) && total > 0 ? total : 0;
}

function percentOf(task, meta) {
  if (statusOf(task) === "Success") return 100;
  const total = knownTotal(meta);
  const pct = Number(meta.percent);
  if (total > 0 && Number.isFinite(pct) && pct > 0) return Math.max(0, Math.min(100, pct));
  const completed = Number(meta.completed);
  if (total > 0 && Number.isFinite(completed)) {
    return Math.max(0, Math.min(100, (completed / total) * 100));
  }
  return 0;
}

const URL_SCHEMES = ["http:", "https:", "ftp:", "ftps:"];
const PROXY_SCHEMES = ["http:", "https:", "socks5:", "socks5h:"];
const VIDEO_HOSTS = [
  "youtube.com", "youtu.be", "vimeo.com", "dailymotion.com", "dai.ly",
  "bilibili.com", "b23.tv", "youku.com", "iqiyi.com", "tiktok.com",
  "twitter.com", "x.com", "twitch.tv", "soundcloud.com",
];

function splitUrls(raw) {
  const seen = new Set();
  const urls = [];
  for (const line of raw.split(/\r?\n/)) {
    const url = line.trim();
    if (!url || url.startsWith("#") || seen.has(url)) continue;
    seen.add(url);
    urls.push(url);
  }
  return urls;
}

function acceptedURL(raw) {
  try {
    const parsed = new URL(raw);
    return Boolean(parsed.hostname) && URL_SCHEMES.includes(parsed.protocol);
  } catch {
    return false;
  }
}

function acceptedProxy(raw) {
  const value = raw.trim();
  if (!value) return true;
  try {
    const parsed = new URL(value);
    return Boolean(parsed.hostname) && PROXY_SCHEMES.includes(parsed.protocol);
  } catch {
    return false;
  }
}

function acceptedReferer(raw) {
  const value = raw.trim();
  if (!value) return true;
  try {
    const parsed = new URL(value);
    return Boolean(parsed.hostname) && (parsed.protocol === "http:" || parsed.protocol === "https:");
  } catch {
    return false;
  }
}

function kindOf(raw) {
  try {
    const parsed = new URL(raw);
    if (parsed.protocol === "ftp:") return "FTP";
    if (parsed.protocol === "ftps:") return "FTPS";
    const path = parsed.pathname.toLowerCase();
    if (path.endsWith(".m3u8") || path.endsWith(".m3u")) return "HLS";
    if (path.endsWith(".mpd")) return "DASH";
    const host = parsed.hostname.toLowerCase().replace(/^www\./, "");
    if (VIDEO_HOSTS.some((name) => host === name || host.endsWith(`.${name}`))) return "视频";
  } catch {
    return "";
  }
  return "HTTP";
}

const OPTIONS_KEY = "idm-download-options";

function readSavedOptions() {
  try {
    const saved = JSON.parse(localStorage.getItem(OPTIONS_KEY) || "{}");
    return saved && typeof saved === "object" ? saved : {};
  } catch {
    return {};
  }
}

function HomePage() {
  const { currentUser } = useContext(AuthContext);
  const saved = useMemo(() => readSavedOptions(), []);
  const [downloadTaskList, setDownloadTaskList] = useState([]);
  const [totalDownloadTaskCount, setTotalDownloadTaskCount] = useState(0);
  const [filter, setFilter] = useState("all");
  const [open, setOpen] = useState(false);
  const [urls, setUrls] = useState("");
  const [rateKbps, setRateKbps] = useState(saved.rateKbps || "");
  const [connections, setConnections] = useState(saved.connections || "");
  const [preferHeight, setPreferHeight] = useState(saved.preferHeight || "");
  const [proxy, setProxy] = useState(saved.proxy || "");
  const [cookiesFromBrowser, setCookiesFromBrowser] = useState(saved.cookiesFromBrowser || "");
  const [referer, setReferer] = useState(saved.referer || "");
  const [cookie, setCookie] = useState("");
  const [cookieFileName, setCookieFileName] = useState("");
  const [username, setUsername] = useState(saved.username || "");
  const [password, setPassword] = useState("");
  const [mirrors, setMirrors] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [queue, setQueue] = useState(null);
  const [dragging, setDragging] = useState(false);
  const urlBox = useRef(null);
  const loadSeq = useRef(0);
  const dragDepth = useRef(0);

  const loadTasks = useCallback(() => {
    const seq = loadSeq.current + 1;
    loadSeq.current = seq;
    const pageSize = 100;
    const readPage = (offset) =>
      new Promise((resolve, reject) => {
        idmServiceApi.idmServiceGetDownloadTaskList({ offset, limit: pageSize }, (err, data) => {
          if (err != null || !data) reject(err || new Error("list failed"));
          else resolve(data);
        });
      });
    (async () => {
      const tasks = [];
      let total = 0;
      for (let offset = 0; offset < 2000; offset += pageSize) {
        const data = await readPage(offset);
        const page = data.downloadTaskList || [];
        total = Number(data.totalDownloadTaskCount) || 0;
        tasks.push(...page);
        if (page.length < pageSize || tasks.length >= total) break;
      }
      if (seq !== loadSeq.current) return;
      setDownloadTaskList(tasks);
      setTotalDownloadTaskCount(total);
    })().catch(() => {});
    fetch("/api/v1/queue", { credentials: "include" })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data && Number.isFinite(Number(data.maxActive))) setQueue(data);
      })
      .catch(() => {});
  }, []);

  const busy = downloadTaskList.some((task) => {
    const status = statusOf(task);
    return status === "Downloading" || status === "Pending";
  });

  useEffect(() => {
    if (!currentUser) return undefined;
    loadTasks();
    const timer = window.setInterval(loadTasks, busy ? 500 : 2000);
    return () => window.clearInterval(timer);
  }, [currentUser, loadTasks, busy]);

  useEffect(() => {
    const openDialog = () => setOpen(true);
    window.addEventListener("idm-new-download", openDialog);
    return () => window.removeEventListener("idm-new-download", openDialog);
  }, []);

  useEffect(() => {
    localStorage.setItem(
      OPTIONS_KEY,
      JSON.stringify({ rateKbps, connections, preferHeight, proxy, cookiesFromBrowser, referer, username })
    );
  }, [rateKbps, connections, preferHeight, proxy, cookiesFromBrowser, referer, username]);

  useEffect(() => {
    if (!open) return undefined;
    setMessage("");
    setError(false);
    urlBox.current?.focus();
    const onKey = (event) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  useEffect(() => {
    if (!currentUser) return undefined;
    const onPaste = (event) => {
      if (open) return;
      const text = event.clipboardData?.getData("text") || "";
      if (!/(https?|ftps?):\/\//i.test(text)) return;
      event.preventDefault();
      setUrls(text.trim());
      setMessage("");
      setError(false);
      setOpen(true);
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
  }, [currentUser, open]);

  const visible = useMemo(
    () => downloadTaskList.filter((task) => matchesFilter(task, filter)),
    [downloadTaskList, filter]
  );

  const stats = useMemo(() => {
    let speed = 0;
    let active = 0;
    let paused = 0;
    let done = 0;
    let failed = 0;
    for (const task of downloadTaskList) {
      const status = statusOf(task);
      if (status === "Downloading") {
        active += 1;
        speed += Number(parseMeta(task)["speed-bps"]) || 0;
      } else if (status === "Paused") {
        paused += 1;
      } else if (status === "Success") {
        done += 1;
      } else if (status === "Failed") {
        failed += 1;
      }
    }
    return { speed, active, paused, done, failed };
  }, [downloadTaskList]);

  function createOne(url, backupUrls) {
    const body = { downloadType: "HTTP", url };
    if (backupUrls && backupUrls.length > 0) {
      body.mirrors = backupUrls;
    }
    const rate = Number(rateKbps);
    if (Number.isFinite(rate) && rate > 0) {
      body.maxBytesPerSecond = Math.round(rate * 1024);
    }
    const conns = Number(connections);
    if (Number.isFinite(conns) && conns > 0) {
      body.maxConnections = Math.round(conns);
    }
    const height = Number(preferHeight);
    if (Number.isFinite(height) && height > 0) {
      body.preferHeight = height;
    }
    if (proxy.trim()) {
      body.proxy = proxy.trim();
    }
    if (cookiesFromBrowser) {
      body.cookiesFromBrowser = cookiesFromBrowser;
    }
    if (referer.trim()) {
      body.referer = referer.trim();
    }
    if (cookie.trim()) {
      body.cookie = cookie.trim();
    }
    if (username.trim()) {
      body.username = username.trim();
    }
    if (password) {
      body.password = password;
    }
    return fetch("/api/v1/tasks", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(async (response) => (response.ok ? null : await response.text()));
  }

  async function handleSubmit(event) {
    event.preventDefault();
    const batch = splitUrls(urls);
    if (batch.length === 0) {
      setError(true);
      setMessage("请每行粘贴一个 http、https、ftp 或 ftps 链接。");
      return;
    }
    if (batch.length > 20) {
      setError(true);
      setMessage("一次最多 20 个链接。");
      return;
    }
    if (batch.some((url) => !acceptedURL(url))) {
      setError(true);
      setMessage("只接受 http、https、ftp、ftps 链接。");
      return;
    }
    if (!acceptedProxy(proxy)) {
      setError(true);
      setMessage("代理要写成 http、https、socks5 或 socks5h 地址。");
      return;
    }
    if (!acceptedReferer(referer)) {
      setError(true);
      setMessage("来源页要写成 http 或 https 地址。");
      return;
    }
    if (password && !username.trim()) {
      setError(true);
      setMessage("填写密码时需要同时填写用户名。");
      return;
    }
    const backupUrls = splitUrls(mirrors);
    if (backupUrls.length > 0 && batch.length !== 1) {
      setError(true);
      setMessage("备用地址只用于单个链接。一次下多个文件时请留空。");
      return;
    }
    if (backupUrls.length > 8) {
      setError(true);
      setMessage("备用地址最多 8 个。");
      return;
    }
    if (backupUrls.some((url) => !acceptedURL(url))) {
      setError(true);
      setMessage("备用地址只接受 http、https、ftp、ftps 链接。");
      return;
    }
    setSubmitting(true);
    setError(false);
    setMessage("");
    const results = await Promise.all(batch.map((url) => createOne(url, backupUrls)));
    const failures = batch.filter((_, index) => results[index]);
    const created = batch.length - failures.length;
    setSubmitting(false);
    loadTasks();
    if (failures.length === 0) {
      setUrls("");
      setMirrors("");
      setCookie("");
      setCookieFileName("");
      setPassword("");
      setError(false);
      setMessage("");
      setOpen(false);
      return;
    }
    setError(true);
    setMessage(`成功 ${created} 个，失败 ${failures.length} 个。请检查链接是否完整。`);
  }

  function pauseTask(task) {
    fetch(`/api/v1/tasks/${task.id}/pause`, { method: "POST", credentials: "include" }).then(() => loadTasks());
  }

  function pauseAll() {
    const targets = downloadTaskList.filter((task) => {
      const status = statusOf(task);
      return status === "Downloading" || status === "Pending";
    });
    Promise.all(
      targets.map((task) =>
        fetch(`/api/v1/tasks/${task.id}/pause`, { method: "POST", credentials: "include" })
      )
    ).then(() => loadTasks());
  }

  function resumeAll() {
    const targets = downloadTaskList.filter((task) => statusOf(task) === "Paused");
    Promise.all(
      targets.map(
        (task) =>
          new Promise((resolve) => {
            idmServiceApi.idmServiceUpdateDownloadTask(task.id, { downloadStatus: "Pending" }, () => resolve());
          })
      )
    ).then(() => loadTasks());
  }

  function clearFinished() {
    const targets = downloadTaskList.filter((task) => statusOf(task) === "Success");
    if (targets.length === 0) return;
    if (!window.confirm(`清除 ${targets.length} 个已完成任务？列表里的文件记录会一起去掉。`)) return;
    Promise.all(
      targets.map(
        (task) =>
          new Promise((resolve) => {
            idmServiceApi.idmServiceDeleteDownloadTask(task.id, () => resolve());
          })
      )
    ).then(() => loadTasks());
  }

  function takeDroppedText(event) {
    event.preventDefault();
    dragDepth.current = 0;
    setDragging(false);
    const text = event.dataTransfer.getData("text/uri-list") || event.dataTransfer.getData("text/plain") || "";
    if (!text.trim()) return;
    setUrls(text.trim());
    setMessage("");
    setError(false);
    setOpen(true);
  }

  function retryTask(task) {
    idmServiceApi.idmServiceUpdateDownloadTask(
      task.id,
      { downloadStatus: "Pending" },
      () => loadTasks()
    );
  }

  function deleteTask(task) {
    const meta = parseMeta(task);
    const name = displayName(task, meta);
    if (!window.confirm(`删除「${name}」？已下载的文件会从列表中移除。`)) return;
    idmServiceApi.idmServiceDeleteDownloadTask(task.id, () => loadTasks());
  }

  function saveTask(task) {
    const link = document.createElement("a");
    link.href = `/api/v1/tasks/${task.id}/content`;
    link.download = displayName(task, parseMeta(task));
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  if (!currentUser) {
    return (
      <div className="homePage">
        <section className="hero">
          <p className="eyebrow">分段下载 · 断点续传 · 批量链接</p>
          <h1>把链接交给下载台</h1>
          <p className="lead">
            多连接切分、失败自动重试、完成后一键保存。登录后即可把一组链接排进队列。
          </p>
        </section>
      </div>
    );
  }

  return (
    <div
      className={dragging ? "homePage dragging" : "homePage"}
      onDragEnter={(event) => {
        event.preventDefault();
        dragDepth.current += 1;
        setDragging(true);
      }}
      onDragOver={(event) => {
        event.preventDefault();
      }}
      onDragLeave={() => {
        dragDepth.current = Math.max(0, dragDepth.current - 1);
        if (dragDepth.current === 0) setDragging(false);
      }}
      onDrop={takeDroppedText}
    >
      <header className="toolbar">
        <div>
          <h1>下载队列</h1>
          <p>
            {totalDownloadTaskCount} 个任务
            {queue ? ` · 同时 ${queue.active}/${queue.maxActive}` : ""}
            {queue && queue.waiting > 0 ? ` · 排队 ${queue.waiting}` : ""}
            {" · 当前速度 "}
            {formatSpeed(stats.speed)}
          </p>
        </div>
        <div className="toolbarActions">
          {downloadTaskList.some((task) => statusOf(task) === "Downloading" || statusOf(task) === "Pending") && (
            <button type="button" onClick={pauseAll}>全部暂停</button>
          )}
          {downloadTaskList.some((task) => statusOf(task) === "Paused") && (
            <button type="button" onClick={resumeAll}>全部继续</button>
          )}
          {downloadTaskList.some((task) => statusOf(task) === "Success") && (
            <button type="button" className="ghost" onClick={clearFinished}>清除已完成</button>
          )}
          <button type="button" className="primary" onClick={() => setOpen(true)}>
            新建下载
          </button>
        </div>
      </header>

      <section className="stats" aria-label="队列概览">
        <div>
          <span>下载中</span>
          <strong>{stats.active}</strong>
        </div>
        <div>
          <span>已暂停</span>
          <strong>{stats.paused}</strong>
        </div>
        <div>
          <span>已完成</span>
          <strong>{stats.done}</strong>
        </div>
        <div>
          <span>失败</span>
          <strong>{stats.failed}</strong>
        </div>
      </section>

      <div className="filters" role="tablist">
        {FILTERS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            aria-selected={filter === item.id}
            className={filter === item.id ? "active" : ""}
            onClick={() => setFilter(item.id)}
          >
            {item.label}
          </button>
        ))}
      </div>

      {visible.length === 0 ? (
        <p className="empty">这个分类里还没有任务。可以把链接拖进来，或直接粘贴。</p>
      ) : (
        <ul className="tasks">
          {visible.map((task) => {
            const meta = parseMeta(task);
            const status = statusOf(task);
            const pct = percentOf(task, meta);
            const eta = formatEta(meta["eta-seconds"]);
            const total = knownTotal(meta);
            const unknownSize = total === 0 && status !== "Success";
            return (
              <li key={task.id} className={`task status-${status}`}>
                <div className="taskMain">
                  <div className="taskTitle">
                    <strong>{displayName(task, meta)}</strong>
                    {kindOf(task.url) && <span className="kind">{kindOf(task.url)}</span>}
                    <span className={`badge badge-${status}`}>{statusLabel(status)}</span>
                  </div>
                  <p className="url" title={task.url}>{task.url}</p>
                  <div className={unknownSize && status === "Downloading" ? "bar unknown" : "bar"} aria-valuemin={0} aria-valuemax={100} aria-valuenow={unknownSize ? undefined : Math.round(pct)} role="progressbar">
                    <span style={{ width: unknownSize ? "35%" : `${pct}%` }} />
                  </div>
                  <div className="meta">
                    <span>{unknownSize ? "大小未知" : `${Math.round(pct)}%`}</span>
                    <span>
                      {formatBytes(meta.completed || (status === "Success" ? meta.size : 0))}
                      {total > 0 ? ` / ${formatBytes(total)}` : ""}
                    </span>
                    {status === "Downloading" && meta.stage ? <span>{meta.stage}</span> : null}
                    {status === "Downloading" && <span>{formatSpeed(meta["speed-bps"])}</span>}
                    {status === "Downloading" && eta && <span>剩余 {eta}</span>}
                    {Number(meta.height) > 0 && <span>{meta.height}p</span>}
                    {Number(meta["max-bytes-per-second"]) > 0 && <span>限速 {formatSpeed(meta["max-bytes-per-second"])}</span>}
                    {Number(meta["prefer-height"]) > 0 && <span>画质 {meta["prefer-height"]}p</span>}
                    {meta.proxy ? <span>代理</span> : null}
                    {meta["cookies-from-browser"] ? <span>Cookie {meta["cookies-from-browser"]}</span> : null}
                    {meta.referer ? <span>来源页</span> : null}
                    {meta["has-cookie"] ? <span>已带 Cookie</span> : null}
                    {meta.username ? <span>{meta.username}</span> : null}
                    {meta["has-password"] ? <span>已带密码</span> : null}
                    {Array.isArray(meta.mirrors) && meta.mirrors.length > 0 ? <span>备用 {meta.mirrors.length}</span> : null}
                    {meta["mirror-note"] ? <span>{meta["mirror-note"]}</span> : null}
                    {meta.active ? <span>{meta.active} 连接</span> : null}
                    {meta.segments ? <span>{meta.segments} 分段</span> : null}
                    {meta.error ? <span className="errorText">{String(meta.error)}</span> : null}
                  </div>
                </div>
                <div className="actions">
                  {status === "Success" && (
                    <button type="button" onClick={() => saveTask(task)}>保存文件</button>
                  )}
                  {(status === "Downloading" || status === "Pending") && (
                    <button type="button" onClick={() => pauseTask(task)}>暂停</button>
                  )}
                  {status === "Paused" && (
                    <button type="button" onClick={() => retryTask(task)}>继续</button>
                  )}
                  {status === "Failed" && (
                    <button type="button" onClick={() => retryTask(task)}>重试</button>
                  )}
                  <button type="button" className="ghost" onClick={() => deleteTask(task)}>删除</button>
                </div>
              </li>
            );
          })}
        </ul>
      )}

      {open && (
        <div className="modalBackdrop" onClick={() => setOpen(false)}>
          <form
            className="modal"
            onClick={(event) => event.stopPropagation()}
            onSubmit={handleSubmit}
          >
            <h2>新建下载</h2>
            <p>每行一个链接，一次最多 20 个。http、https、ftp、ftps 都可以，m3u8、mpd 和视频页会走对应引擎。同时下载满了的任务会先排队，空出位置后自动开始。下面的选项对这一批都生效。</p>
            <div className="options">
              <input
                type="number"
                min="1"
                inputMode="numeric"
                placeholder="限速 KB/s，留空不限"
                value={rateKbps}
                onChange={(event) => setRateKbps(event.target.value)}
              />
              <input
                type="number"
                min="1"
                max="32"
                inputMode="numeric"
                placeholder="连接数，留空自动"
                value={connections}
                onChange={(event) => setConnections(event.target.value)}
              />
              <select value={preferHeight} onChange={(event) => setPreferHeight(event.target.value)} aria-label="画质">
                <option value="">画质自动</option>
                <option value="2160">2160p</option>
                <option value="1080">1080p</option>
                <option value="720">720p</option>
                <option value="480">480p</option>
                <option value="360">360p</option>
              </select>
              <select value={cookiesFromBrowser} onChange={(event) => setCookiesFromBrowser(event.target.value)} aria-label="浏览器 Cookie">
                <option value="">不用浏览器 Cookie</option>
                <option value="chrome">Chrome</option>
                <option value="firefox">Firefox</option>
                <option value="edge">Edge</option>
                <option value="chromium">Chromium</option>
                <option value="brave">Brave</option>
                <option value="safari">Safari</option>
              </select>
            </div>
            <input
              className="proxy"
              value={proxy}
              onChange={(event) => {
                setProxy(event.target.value);
                setMessage("");
                setError(false);
              }}
              placeholder="代理，留空直连"
            />
            <input
              className="proxy"
              value={referer}
              onChange={(event) => {
                setReferer(event.target.value);
                setMessage("");
                setError(false);
              }}
              placeholder="来源页 Referer，可留空"
            />
            <textarea
              className="cookieBox"
              value={cookieFileName ? "" : cookie}
              onChange={(event) => {
                setCookie(event.target.value);
                setCookieFileName("");
                setMessage("");
                setError(false);
              }}
              placeholder={cookieFileName ? "已导入 Cookie 文件，内容已隐藏" : "Cookie，或粘贴 cookies.txt 内容，只用于这一批"}
              autoComplete="off"
              spellCheck={false}
              readOnly={Boolean(cookieFileName)}
            />
            <label className="cookieFile">
              <input
                type="file"
                accept=".txt,text/plain"
                onChange={async (event) => {
                  const file = event.target.files && event.target.files[0];
                  event.target.value = "";
                  if (!file) return;
                  const text = await file.text();
                  setCookie(text);
                  setCookieFileName(file.name);
                  setMessage("");
                  setError(false);
                }}
              />
              {cookieFileName ? `已导入 ${cookieFileName}` : "导入 cookies.txt"}
            </label>
            {cookieFileName ? (
              <button
                type="button"
                className="ghost"
                onClick={() => {
                  setCookie("");
                  setCookieFileName("");
                }}
              >
                清除已导入 Cookie
              </button>
            ) : null}
            <div className="options">
              <input
                value={username}
                onChange={(event) => {
                  setUsername(event.target.value);
                  setMessage("");
                  setError(false);
                }}
                placeholder="用户名"
                autoComplete="off"
              />
              <input
                type="password"
                value={password}
                onChange={(event) => {
                  setPassword(event.target.value);
                  setMessage("");
                  setError(false);
                }}
                placeholder="密码，只用于这一批"
                autoComplete="new-password"
              />
            </div>
            <textarea
              className="cookieBox"
              value={mirrors}
              onChange={(event) => {
                setMirrors(event.target.value);
                setMessage("");
                setError(false);
              }}
              placeholder={"备用地址，每行一个。主地址失败后按顺序换源，只用于单个链接。"}
              rows={3}
            />
            <textarea
              ref={urlBox}
              value={urls}
              onChange={(event) => {
                setUrls(event.target.value);
                setMessage("");
                setError(false);
              }}
              placeholder={"https://example.com/file.zip\nftp://files.example/a.bin\nhttps://www.youtube.com/watch?v=abc"}
              rows={8}
              required
            />
            {message && <div className={error ? "errorText" : "okText"}>{message}</div>}
            <div className="modalActions">
              <button type="button" className="ghost" onClick={() => setOpen(false)}>取消</button>
              <button type="submit" className="primary" disabled={submitting}>
                {submitting ? "正在加入…" : "开始下载"}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

function statusLabel(status) {
  if (status === "Downloading") return "下载中";
  if (status === "Success") return "完成";
  if (status === "Failed") return "失败";
  if (status === "Pending") return "排队";
  if (status === "Paused") return "已暂停";
  return status;
}

export default HomePage;
