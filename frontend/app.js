let modoCadastro = false;

function parseJwt(token) {
  try {
    const base64Url = token.split(".")[1];
    const base64 = base64Url.replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(base64));
  } catch {
    return {};
  }
}

function formatarDataLocal(isoString) {
  if (!isoString) return "";
  const data = new Date(isoString);
  if (Number.isNaN(data.getTime())) return isoString;
  return data.toLocaleString("pt-BR", {
    dateStyle: "short",
    timeStyle: "medium"
  });
}

function extrairMensagemErro(data, fallback) {
  if (!data || !data.detail) return fallback;
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail
      .map((err) => `${(err.loc || []).slice(-1)[0] || "campo"}: ${err.msg}`)
      .join(" | ");
  }
  return JSON.stringify(data.detail);
}

function alternarModoAuth(limparCampos = true) {
  modoCadastro = !modoCadastro;
  document.getElementById("name-field").classList.toggle("hidden", !modoCadastro);
  document.getElementById("auth-title").textContent = modoCadastro
    ? "Cadastrar Conta de Cliente"
    : "Entrar no Sistema";
  document.getElementById("btn-auth").textContent = modoCadastro ? "Cadastrar" : "Entrar";
  document.getElementById("btn-toggle-auth").textContent = modoCadastro
    ? "Já tenho conta"
    : "Criar conta";

  if (limparCampos) {
    document.getElementById("auth-msg").textContent = "";
    if (modoCadastro) {
      document.getElementById("name").value = "";
      document.getElementById("email").value = "";
      document.getElementById("password").value = "";
    }
  }
}

async function autenticar() {
  const name = document.getElementById("name").value.trim();
  const email = document.getElementById("email").value.trim();
  const password = document.getElementById("password").value;
  const msg = document.getElementById("auth-msg");

  if (modoCadastro && !name) {
    msg.className = "msg err";
    msg.textContent = "Informe o seu nome para criar a conta.";
    return;
  }

  if (!email || !password) {
    msg.className = "msg err";
    msg.textContent = "Preencha e-mail e senha.";
    return;
  }

  msg.className = "msg";
  msg.textContent = modoCadastro ? "Cadastrando conta de cliente..." : "Autenticando...";

  const endpoint = modoCadastro ? "/api/auth/register" : "/api/auth/login";
  const payload = modoCadastro
    ? { name, email, password, role: "cliente" }
    : { email, password };

  try {
    const resp = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await resp.json().catch(() => ({}));

    if (!resp.ok) {
      msg.className = "msg err";
      msg.textContent = `(${resp.status}) ${extrairMensagemErro(data, "Falha na autenticação.")}`;
      return;
    }

    if (modoCadastro) {
      document.getElementById("name").value = "";
      msg.className = "msg ok";
      msg.textContent = "Conta de cliente criada! Clique em 'Entrar' para acessar.";
      alternarModoAuth(false);
      return;
    }

    const token = data.access_token || data.token;
    localStorage.setItem("jwt_token", token);
    localStorage.setItem("user_email", email);
    inicializarSessao();
  } catch {
    msg.className = "msg err";
    msg.textContent = "Erro de conexão com o servidor.";
  }
}

function logout() {
  localStorage.removeItem("jwt_token");
  localStorage.removeItem("user_email");
  document.getElementById("auth-section").classList.remove("hidden");
  document.getElementById("app-section").classList.add("hidden");
  document.getElementById("user-bar").classList.add("hidden");
}

function inicializarSessao() {
  const token = localStorage.getItem("jwt_token");
  if (!token) return;

  const payload = parseJwt(token);
  if (payload.exp && payload.exp * 1000 < Date.now()) {
    logout();
    return;
  }

  const role = payload.role || "cliente";
  const emailSalvo = localStorage.getItem("user_email");
  const emailExibicao = payload.email || emailSalvo || payload.sub || "usuário";

  document.getElementById("auth-section").classList.add("hidden");
  document.getElementById("app-section").classList.remove("hidden");
  document.getElementById("user-bar").classList.remove("hidden");

  document.getElementById("user-avatar").textContent = emailExibicao.charAt(0).toUpperCase();
  document.getElementById("user-email").textContent = emailExibicao;

  const roleEl = document.getElementById("user-role");
  roleEl.textContent = role.toUpperCase();
  roleEl.classList.toggle("admin", role === "admin");

  if (role === "admin") {
    document.getElementById("upload-section").classList.remove("hidden");
  } else {
    document.getElementById("upload-section").classList.add("hidden");
  }

  consultar();
}

async function enviarFoto() {
  const token = localStorage.getItem("jwt_token");
  const input = document.getElementById("foto-input");
  const msg = document.getElementById("upload-msg");

  if (!input.files.length) {
    msg.className = "msg err";
    msg.textContent = "Selecione um arquivo JPEG antes de enviar.";
    return;
  }

  const formData = new FormData();
  formData.append("file", input.files[0]);

  msg.className = "msg";
  msg.textContent = "Processando YOLOv8n + Tesseract OCR e enviando para SeaweedFS...";

  try {
    const resp = await fetch("/api/fotos/upload", {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
      body: formData
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      msg.className = "msg err";
      msg.textContent = extrairMensagemErro(data, "Erro ao enviar foto.");
      return;
    }
    msg.className = "msg ok";
    msg.textContent = `Sucesso! Objetos: [${data.yolo_objects.join(", ")}] | OCR: "${data.ocr_text}" | Captura: ${formatarDataLocal(data.captured_at)}`;
    input.value = "";
    consultar();
  } catch {
    msg.className = "msg err";
    msg.textContent = "Falha de rede no envio da imagem.";
  }
}

async function excluirFoto(s3Key) {
  const confirmar = window.confirm(
    `Deseja excluir permanentemente a foto "${s3Key}"?`
  );
  if (!confirmar) return;

  const token = localStorage.getItem("jwt_token");
  const msg = document.getElementById("consulta-msg");
  msg.className = "msg";
  msg.textContent = "Excluindo foto do SeaweedFS...";

  try {
    const resp = await fetch(`/api/consulta/fotos/${encodeURIComponent(s3Key)}`, {
      method: "DELETE",
      headers: { Authorization: `Bearer ${token}` }
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      msg.className = "msg err";
      msg.textContent = extrairMensagemErro(data, "Não foi possível excluir a foto.");
      return;
    }

    msg.className = "msg ok";
    msg.textContent = `Foto "${s3Key}" removida com sucesso.`;
    consultar();
  } catch {
    msg.className = "msg err";
    msg.textContent = "Erro de rede ao tentar excluir a foto.";
  }
}

async function consultar() {
  const token = localStorage.getItem("jwt_token");
  const inicioVal = document.getElementById("inicio").value;
  const fimVal = document.getElementById("fim").value;
  const msg = document.getElementById("consulta-msg");

  if (!inicioVal || !fimVal) {
    msg.className = "msg err";
    msg.textContent = "Preencha as datas de início e fim.";
    return;
  }

  const inicioIso = new Date(inicioVal).toISOString();
  const fimIso = new Date(fimVal).toISOString();

  msg.className = "msg";
  msg.textContent = "Executando consulta cruzada (SeaweedFS + InfluxDB 2)...";

  try {
    const url = `/api/consulta?inicio=${encodeURIComponent(inicioIso)}&fim=${encodeURIComponent(fimIso)}`;
    const resp = await fetch(url, {
      headers: { Authorization: `Bearer ${token}` }
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      msg.className = "msg err";
      msg.textContent = extrairMensagemErro(data, "Erro na consulta.");
      return;
    }

    msg.textContent = "";
    renderizarResultados(data, token);
  } catch {
    msg.className = "msg err";
    msg.textContent = "Erro ao conectar com /api/consulta.";
  }
}

function renderizarResultados(data, token) {
  const role = parseJwt(token).role || "cliente";
  const resumo = document.getElementById("resumo-box");
  resumo.classList.remove("hidden");
  resumo.innerHTML = `
    <div class="stat">
      <span class="stat-label">Fotos Capturadas</span>
      <span class="stat-value">${data.resumo.total_fotos}</span>
    </div>
    <div class="stat purple">
      <span class="stat-label">Leituras InfluxDB</span>
      <span class="stat-value">${data.resumo.total_medicoes}</span>
    </div>
    <div class="stat">
      <span class="stat-label">Janela de Pareamento</span>
      <span class="stat-value">±${data.periodo.tolerancia_pareamento_minutos} min</span>
    </div>
  `;

  const grid = document.getElementById("fotos-grid");
  if (!data.fotos.length) {
    grid.innerHTML = "<p class='muted-text'>Nenhuma foto encontrada nesse intervalo.</p>";
  } else {
    grid.innerHTML = data.fotos
      .map((f) => {
        const tags = (f.yolo_objects || [])
          .map((obj) => `<span class="badge">${obj}</span>`)
          .join("");
        const m = f.medicao_pareada;
        const sensorHtml = m
          ? `<div class="sensor-box">
               <div class="sensor-header">
                 <span title="UTC: ${m.timestamp}">Sensor: ${formatarDataLocal(m.timestamp)}</span>
                 <span>Δ ${m.diferenca_segundos}s</span>
               </div>
               <div class="sensor-grid">
                 <div class="metric">
                   <span class="metric-name">Temperatura</span>
                   <span class="metric-val temp">${m.temperature} °C</span>
                 </div>
                 <div class="metric">
                   <span class="metric-name">Umidade</span>
                   <span class="metric-val hum">${m.humidity} %</span>
                 </div>
                 <div class="metric">
                   <span class="metric-name">Pressão</span>
                   <span class="metric-val press">${m.pressure} hPa</span>
                 </div>
                 <div class="metric">
                   <span class="metric-name">RSSI</span>
                   <span class="metric-val rssi">${m.rssi} dBm</span>
                 </div>
               </div>
             </div>`
          : `<div class="sensor-box muted-text">Sem medição dentro de ±5 min.</div>`;

        const deleteBtnHtml =
          role === "admin"
            ? `<button type="button" class="btn-delete-foto" data-key="${f.arquivo}" title="Excluir foto">Excluir</button>`
            : "";

        return `
          <article class="foto-card">
            <div class="foto-media">
              <img src="${f.imagem_url}?token=${encodeURIComponent(token)}" alt="${f.arquivo}" loading="lazy" />
              ${deleteBtnHtml}
              <span class="foto-time-badge" title="UTC: ${f.captured_at}">${formatarDataLocal(f.captured_at)}</span>
            </div>
            <div class="foto-body">
              <div class="badges-row">${tags || '<span class="badge">none</span>'}</div>
              <div class="ocr-line"><strong>OCR:</strong> ${f.ocr_text || '<em class="muted-text">nenhum texto</em>'}</div>
              ${sensorHtml}
            </div>
          </article>
        `;
      })
      .join("");
  }

  const tbody = document.getElementById("medicoes-tbody");
  tbody.innerHTML = data.medicoes
    .map(
      (m) => `
      <tr>
        <td title="UTC: ${m.timestamp}">${formatarDataLocal(m.timestamp)}</td>
        <td>${m.sensor_id}</td>
        <td class="metric-val temp">${m.temperature}</td>
        <td class="metric-val hum">${m.humidity}</td>
        <td class="metric-val press">${m.pressure}</td>
        <td class="metric-val rssi">${m.rssi}</td>
      </tr>
    `
    )
    .join("");
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("btn-auth").addEventListener("click", autenticar);
  document
    .getElementById("btn-toggle-auth")
    .addEventListener("click", () => alternarModoAuth(true));
  document.getElementById("btn-logout").addEventListener("click", logout);
  document.getElementById("btn-upload").addEventListener("click", enviarFoto);
  document.getElementById("btn-consultar").addEventListener("click", consultar);

  document.getElementById("password").addEventListener("keydown", (e) => {
    if (e.key === "Enter") autenticar();
  });

  document.getElementById("fotos-grid").addEventListener("click", (e) => {
    const btn = e.target.closest(".btn-delete-foto");
    if (btn && btn.dataset.key) {
      excluirFoto(btn.dataset.key);
    }
  });

  inicializarSessao();
});