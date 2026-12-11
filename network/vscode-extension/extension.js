const vscode = require('vscode');
const fs = require('fs');
const path = require('path');
const os = require('os');

function activate(context) {
  let panel;
  const output = vscode.window.createOutputChannel('GNS3 Live Lab');
  let config;
  let token = process.env.GNS3_ACCESS_TOKEN || '';
  let authPromise;
  let activeProjectName = '';
  let activeProjectId = '';
  let pollTimer;
  let statusFile = '';
  const configuredNodeNames = new Set();

  const send = (message) => panel?.webview.postMessage(message);
  const log = (message, level = 'info') => {
    output.appendLine(`${level.toUpperCase()}: ${message}`);
    send({ type: 'log', message, level });
  };

  async function readConfig() {
    const folder = vscode.workspace.workspaceFolders?.[0];
    if (!folder) throw new Error('Open the Network_QA workspace first.');
    let root = folder.uri.fsPath;
    while (root !== path.dirname(root) && !fs.existsSync(path.join(root, 'network', 'qa_config.json'))) {
      root = path.dirname(root);
    }
    const configPath = path.join(root, 'network', 'qa_config.json');
    if (!fs.existsSync(configPath)) throw new Error('Could not locate network/qa_config.json from the open workspace.');
    const parsed = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    return { ...parsed, _root: root, _configPath: configPath };
  }

  function apiUrl(route) {
    const prefix = (config.api_prefix || '/v3').replace(/\/$/, '');
    return `${config.controller_url.replace(/\/$/, '')}${prefix}${route}`;
  }

  async function request(route, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await fetch(apiUrl(route), { ...options, headers });
    if (!response.ok) {
      const body = await response.text();
      const error = new Error(`GNS3 API ${response.status}: ${body.slice(0, 300)}`);
      error.status = response.status;
      throw error;
    }
    if (response.status === 204) return null;
    return response.json();
  }

  async function ensureApiAccess() {
    if (authPromise) return authPromise;
    authPromise = (async () => {
      try {
        // /version may be public; /projects is protected when authentication is enabled.
        await request('/projects');
        return;
      } catch (error) {
        if (error.status === 401) {
          throw new Error('GNS3 login is required. Run gns3-live in the terminal and enter your credentials there.');
        }
        throw error;
      }
    })();
    try {
      await authPromise;
    } finally {
      authPromise = undefined;
    }
  }

  async function findProject(name) {
    const projects = await request('/projects');
    return Array.isArray(projects) ? projects.find((project) => project.name === name) : undefined;
  }

  async function pollTopology() {
    if (!activeProjectName || !panel) return;
    try {
      let project = activeProjectId ? { project_id: activeProjectId } : await findProject(activeProjectName);
      if (!project) return;
      activeProjectId = project.project_id;
      const [nodes, links] = await Promise.all([
        request(`/projects/${activeProjectId}/nodes`),
        request(`/projects/${activeProjectId}/links`)
      ]);
      if (statusFile) {
        try {
          const state = JSON.parse(fs.readFileSync(statusFile, 'utf8'));
          for (const name of (Array.isArray(state.configured) ? state.configured : [])) configuredNodeNames.add(name);
        } catch (error) {
          if (error.code !== 'ENOENT') log(`Could not read router configuration status: ${error.message}`, 'error');
        }
      }
      send({ type: 'topology', nodes: Array.isArray(nodes) ? nodes : [], links: Array.isArray(links) ? links : [], configuredNodes: [...configuredNodeNames], projectName: activeProjectName });
    } catch (error) {
      log(error.message, 'error');
    }
  }

  function startPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTopology();
    pollTimer = setInterval(pollTopology, 1200);
  }

  async function handleWebviewMessage(message) {
    if (message.command === 'launch') {
      const terminal = vscode.window.createTerminal({ name: 'GNS3 Live Lab Setup', cwd: config?._root });
      terminal.show();
      terminal.sendText('gns3-live');
    }
    if (message.command === 'refresh') {
      try {
        await ensureApiAccess();
        if (!activeProjectName) activeProjectName = config.project_name;
        startPolling();
      } catch (error) {
        log(error.message, 'error');
      }
    }
  }

  async function openPanel() {
    config = await readConfig();
    if (!panel) {
      panel = vscode.window.createWebviewPanel('gns3LiveCanvas', 'GNS3 Live Lab', vscode.ViewColumn.Beside, {
        enableScripts: true,
        retainContextWhenHidden: true
      });
      panel.webview.html = getHtml(panel.webview);
      panel.webview.onDidReceiveMessage(handleWebviewMessage);
      panel.onDidDispose(() => {
        panel = undefined;
        if (pollTimer) clearInterval(pollTimer);
      });
    } else {
      panel.reveal(vscode.ViewColumn.Beside);
    }
    activeProjectName = activeProjectName || config.project_name;
    try {
      await ensureApiAccess();
      await pollTopology();
      startPolling();
      log(`Connected to ${config.controller_url}.`);
    } catch (error) {
      log(error.message, 'error');
      output.show(true);
      vscode.window.showErrorMessage(`GNS3 Live Lab: ${error.message}`);
    }
  }

  function loadLaunchToken(authFile) {
    const uid = typeof process.getuid === 'function' ? process.getuid() : undefined;
    if (uid === undefined || !authFile) return;
    const prefix = path.join(os.tmpdir(), `gns3-live-auth-${uid}-`);
    if (!authFile.startsWith(prefix)) return;
    try {
      const stat = fs.lstatSync(authFile);
      if (!stat.isFile() || stat.uid !== uid || (stat.mode & 0o077) !== 0) {
        throw new Error('Temporary GNS3 login token has unsafe file permissions.');
      }
      token = fs.readFileSync(authFile, 'utf8').trim();
      fs.unlinkSync(authFile);
    } catch (error) {
      output.appendLine(`Could not read terminal login token: ${error.message}`);
    }
  }

  function loadStatusFile(candidate) {
    const uid = typeof process.getuid === 'function' ? process.getuid() : undefined;
    if (uid === undefined || !candidate) return;
    const prefix = path.join(os.tmpdir(), `gns3-live-state-${uid}-`);
    if (!candidate.startsWith(prefix)) return;
    try {
      const stat = fs.lstatSync(candidate);
      if (!stat.isFile() || stat.uid !== uid || (stat.mode & 0o077) !== 0) return;
      statusFile = candidate;
      configuredNodeNames.clear();
    } catch (error) {
      output.appendLine(`Could not read router configuration status file: ${error.message}`);
    }
  }

  context.subscriptions.push(vscode.commands.registerCommand('gns3LiveLab.open', openPanel));
  context.subscriptions.push(vscode.window.registerUriHandler({
    handleUri(uri) {
      if (uri.path === '/open') {
        const params = new URLSearchParams(uri.query);
        if (params.has('projectName')) {
          activeProjectName = params.get('projectName').trim();
          activeProjectId = '';
        }
        loadLaunchToken(params.get('authFile'));
        loadStatusFile(params.get('statusFile'));
        openPanel().catch((error) => {
          output.appendLine(`ERROR: ${error.stack || error.message}`);
          output.show(true);
          vscode.window.showErrorMessage(`GNS3 Live Lab: ${error.message}`);
        });
      }
    }
  }));
  context.subscriptions.push(output, { dispose: () => { if (pollTimer) clearInterval(pollTimer); } });
}

function getHtml(webview) {
  const nonce = [...Array(32)].map(() => Math.random().toString(36)[2]).join('');
  return `<!doctype html><html><head><meta charset="utf-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}';">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style nonce="${nonce}">
    body{font:13px var(--vscode-font-family);color:var(--vscode-foreground);background:var(--vscode-editor-background);margin:0;padding:12px}
    header{display:flex;gap:8px;align-items:center;flex-wrap:wrap}button{background:var(--vscode-button-background);color:var(--vscode-button-foreground);border:0;padding:7px 10px;cursor:pointer}
    #project{font-weight:700;margin-left:auto}#canvas{height:760px;margin-top:10px;border:1px solid var(--vscode-panel-border);background:var(--vscode-sideBar-background);width:100%}
    .router{stroke:rgba(255,255,255,.9);stroke-width:2;filter:drop-shadow(0 3px 5px rgba(0,0,0,.3))}.routerText{fill:#fff;font-size:16px;font-weight:700;text-anchor:middle;dominant-baseline:middle}
    .routerIcon{fill:none;stroke:#fff;stroke-width:3;stroke-linecap:round;stroke-linejoin:round}
    .link{stroke:var(--vscode-descriptionForeground);stroke-width:5}.endpointHalo{fill:#ffd43b;opacity:.45;transform-box:fill-box;transform-origin:center;animation:endpointPulse 1.3s ease-in-out infinite}.endpoint{fill:#ffd43b;stroke:#fff2b2;stroke-width:3}
    @keyframes endpointPulse{0%,100%{transform:scale(.85);opacity:.35}50%{transform:scale(1.2);opacity:.75}}
    #logs{height:120px;overflow:auto;margin-top:10px;border:1px solid var(--vscode-panel-border);padding:8px;font-family:var(--vscode-editor-font-family);white-space:pre-wrap}
    .error{color:var(--vscode-errorForeground)}.success{color:var(--vscode-testing-iconPassed)}.muted{color:var(--vscode-descriptionForeground)}
  </style></head><body>
  <header><button id="launch">Start setup in terminal</button><button id="refresh">Refresh canvas</button><span id="project">Waiting for project</span></header>
  <svg id="canvas" viewBox="0 0 400 1100" preserveAspectRatio="xMidYMin meet" role="img" aria-label="Live GNS3 topology"></svg>
  <div id="logs" aria-live="polite"><span class="muted">Setup progress will appear here.</span></div>
  <script nonce="${nonce}">
    const vscode=acquireVsCodeApi();const logs=document.getElementById('logs');const svg=document.getElementById('canvas');
    document.getElementById('launch').onclick=()=>vscode.postMessage({command:'launch'});
    document.getElementById('refresh').onclick=()=>vscode.postMessage({command:'refresh'});
    function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
    function addLog(text,level='info'){const row=document.createElement('div');row.className=level;row.textContent=text;logs.appendChild(row);logs.scrollTop=logs.scrollHeight;while(logs.children.length>180)logs.removeChild(logs.firstChild);}
    function draw(nodes,links,configuredNodes){const configured=new Set(configuredNodes);const halfW=78,halfH=32,order=['CE1','PE1','P1','P2','PE2','CE2'],colors={CE1:'#3b82f6',CE2:'#3b82f6',PE1:'#8b5cf6',PE2:'#8b5cf6',P1:'#ed9b32',P2:'#ed9b32'};const byId=new Map(nodes.map(n=>[n.node_id,n]));const xy=new Map();
      nodes.forEach((n,i)=>{const idx=order.indexOf(n.name),row=idx>=0?idx:i;xy.set(n.node_id,[200,75+row*190]);});
      let out='',endpoints=[];for(const l of links){const ends=(l.nodes||[]).map(e=>byId.get(e.node_id)).filter(Boolean);if(ends.length!==2)continue;const a=xy.get(ends[0].node_id),b=xy.get(ends[1].node_id);if(!a||!b)continue;const dx=b[0]-a[0],dy=b[1]-a[1],scale=1/Math.max(Math.abs(dx)/halfW,Math.abs(dy)/halfH,1);const pa=[a[0]+dx*scale,a[1]+dy*scale],pb=[b[0]-dx*scale,b[1]-dy*scale];out+='<line class="link" x1="'+pa[0]+'" y1="'+pa[1]+'" x2="'+pb[0]+'" y2="'+pb[1]+'"/>';if(configured.has(ends[0].name))endpoints.push(pa);if(configured.has(ends[1].name))endpoints.push(pb);}
      for(const n of nodes){const p=xy.get(n.node_id),color=colors[n.name]||'#0f9d8a';out+='<rect class="router" x="'+(p[0]-halfW)+'" y="'+(p[1]-halfH)+'" width="'+(halfW*2)+'" height="'+(halfH*2)+'" rx="12" fill="'+color+'"/><g class="routerIcon" transform="translate('+p[0]+' '+(p[1]-9)+')"><circle r="12"/><path d="M-8 0H8 M0-8V8 M-8-3l-3 3 3 3 M8-3l3 3-3 3 M-3-8l3-3 3 3 M-3 8l3 3 3-3"/></g><text class="routerText" x="'+p[0]+'" y="'+(p[1]+21)+'">'+esc(n.name||'Router')+'</text>';}
      for(const p of endpoints)out+='<circle class="endpointHalo" cx="'+p[0]+'" cy="'+p[1]+'" r="22"/><circle class="endpoint" cx="'+p[0]+'" cy="'+p[1]+'" r="12"/>';
      svg.innerHTML=out||'<text x="24" y="35" fill="currentColor">Waiting for routers…</text>';}
    window.addEventListener('message',e=>{const m=e.data;if(m.type==='log')addLog(m.message,m.level);if(m.type==='clear'){logs.innerHTML='';svg.innerHTML='';}if(m.type==='topology'){document.getElementById('project').textContent=m.projectName;draw(m.nodes,m.links,m.configuredNodes||[]);}});
    vscode.postMessage({command:'refresh'});
  </script></body></html>`;
}

function deactivate() {}
module.exports = { activate, deactivate };
