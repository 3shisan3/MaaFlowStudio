(() => {
  const $ = (id) => document.getElementById(id);

  const state = {
    status: null,
    connMode: "adb",
    exportMode: "maapcr",
    connected: false,
    recording: false,
    verifying: false,
    takeoverMode: false,
    inspectStepId: null,
    recropMode: false,
    tasks: [],
    steps: [],
    currentTaskNum: 1,
    stepRunState: {}, // step_id -> 'running' | 'retrying' | 'failed'
    canvasW: 1280,
    canvasH: 720,
    liveTimer: null,
    liveImg: new Image(),
    inspectImg: new Image(),
    ripples: [],
    probeOverlay: null, // { until, hit, box, roi, score, algorithm, all_boxes }
    lastTraceDoc: null,
    dragStart: null,
    dragCurrent: null,
    dragTime: 0,
    adbDevices: [],
    win32Windows: [],
  };

  const canvas = $("gameCanvas");
  const ctx = canvas.getContext("2d");

  function toast(msg, ms = 2600) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function addLog(text, level = "") {
    const body = $("logBody");
    const div = document.createElement("div");
    div.className = `log-line ${level}`;
    const t = new Date().toTimeString().slice(0, 8);
    div.textContent = `[${t}] ${text}`;
    body.appendChild(div);
    body.scrollTop = body.scrollHeight;
  }

  async function api(url, method = "GET", body = null) {
    const opt = { method, headers: {} };
    if (body !== null) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    const res = await fetch(url, opt);
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  // =========================================================================
  // 初始化 & 状态同步
  // =========================================================================
  async function refreshStatus() {
    const st = await api("/api/status");
    state.status = st;
    state.connected = !!st.controller?.connected;
    state.recording = !!st.recording;
    state.verifying = !!st.verifying;
    state.tasks = st.tasks || [];
    state.steps = st.steps || [];
    state.currentTaskNum = st.current_task_number || 1;

    // 顶部内核徽章
    const chip = $("runtimeChip");
    if (st.runtime?.available) {
      chip.textContent = `MaaFW ${st.runtime.version} · ${st.runtime.ocr_available ? "OCR就绪" : "无OCR"}`;
      chip.classList.remove("err");
    } else {
      chip.textContent = "未检测到 MaaFramework.dll";
      chip.classList.add("err");
    }

    // 填充 Win32 预设
    const presetSel = $("selectWin32Preset");
    if (!presetSel.options.length && st.win32_presets) {
      Object.entries(st.win32_presets).forEach(([k, label]) => {
        const o = document.createElement("option");
        o.value = k;
        o.textContent = label;
        presetSel.appendChild(o);
      });
    }

    // 会话名称与档位
    const meta = st.session || {};
    $("inpTaskName").value = meta.task_name || "DailyAutoTask";
    $("inpTaskLabel").value = meta.task_label || "日常自动任务";
    $("expTaskName").value = meta.task_name || "DailyAutoTask";
    $("expTaskLabel").value = meta.task_label || "日常自动任务";
    if (meta.anti_lag_profile) $("selectAntiLag").value = meta.anti_lag_profile;

    // 导出目标默认路径
    syncExportDefaults();

    // 按钮与引导状态
    updateControlsUI();
    renderSteps();
    updateSummary(meta.summary);

    if (state.connected && !state.liveTimer) startLiveLoop();
    if (!state.connected) stopLiveLoop();
  }

  function updateControlsUI() {
    const conn = state.connected;
    const rec = state.recording;
    const ver = state.verifying;

    $("btnDisconnectAdb").classList.toggle("hidden", !(conn && state.status?.controller?.type === "adb"));
    $("btnDisconnectWin32").classList.toggle("hidden", !(conn && state.status?.controller?.type === "win32"));
    $("extHookWrap").classList.toggle("hidden", !(conn && state.status?.controller?.type === "win32"));

    $("canvasPlaceholder").classList.toggle("hidden", conn || !!state.inspectStepId);
    canvas.classList.toggle("hidden", !conn && !state.inspectStepId);
    $("coordBadge").classList.toggle("hidden", !conn && !state.inspectStepId);

    const recBtn = $("btnRecordToggle");
    recBtn.disabled = !conn || ver;
    recBtn.classList.toggle("recording", rec);
    recBtn.textContent = rec ? "⏹ 停止录制并自动识别生成" : "🔴 开始录制（玩一遍就行）";
    const markBtn = $("btnMarkNextTask");
    markBtn.classList.toggle("hidden", !rec);
    markBtn.textContent = `➕ 切分下一任务 (当前第${state.currentTaskNum}项)`;
    $("recBadge").classList.toggle("hidden", !rec);
    $("canvasStage").classList.toggle("recording", rec);
    $("canvasStage").classList.toggle("takeover", state.takeoverMode);
    $("takeoverBanner").classList.toggle("hidden", !state.takeoverMode);

    const verBtn = $("btnVerifyToggle");
    verBtn.disabled = !conn || rec || state.steps.length === 0;
    verBtn.className = ver ? "btn danger" : "btn success";
    verBtn.textContent = ver ? "⏹ 停止试跑" : "▶ 一键试跑验证";

    // 更新 3 步引导条
    const pills = document.querySelectorAll(".step-pill");
    const stage = !conn ? 1 : (rec || state.steps.length === 0 ? 2 : 3);
    pills.forEach((p) => {
      const s = Number(p.dataset.stage);
      p.classList.toggle("active", s === stage);
      p.classList.toggle("done", s < stage);
    });
  }

  // =========================================================================
  // 实时画布流与交互（点击 / 长按 / 拖拽滑动 / 框选重裁 / 接管补录）
  // =========================================================================
  function startLiveLoop() {
    stopLiveLoop();
    let inflight = false;
    state.liveTimer = setInterval(() => {
      if (inflight || !state.connected || state.inspectStepId) return;
      inflight = true;
      const img = new Image();
      img.onload = () => {
        state.liveImg = img;
        state.canvasW = img.naturalWidth || 1280;
        state.canvasH = img.naturalHeight || 720;
        drawCanvas();
        inflight = false;
      };
      img.onerror = () => { inflight = false; };
      img.src = `/api/frame?t=${Date.now()}`;
    }, 150);
  }

  function stopLiveLoop() {
    if (state.liveTimer) {
      clearInterval(state.liveTimer);
      state.liveTimer = null;
    }
  }

  function drawCanvas() {
    const img = state.inspectStepId ? state.inspectImg : state.liveImg;
    if (!img || !img.naturalWidth) return;
    if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
    }
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(img, 0, 0);

    // 预览步骤时叠加识别框、ROI 框、点击红点
    if (state.inspectStepId) {
      const st = state.steps.find((x) => x.step_id === state.inspectStepId);
      if (st) {
        if (st.roi && st.roi.length === 4) {
          ctx.save();
          ctx.strokeStyle = "#38bdf8";
          ctx.lineWidth = 3;
          ctx.setLineDash([10, 6]);
          ctx.strokeRect(st.roi[0], st.roi[1], st.roi[2], st.roi[3]);
          ctx.restore();
        }
        if (st.template_box && st.template_box.length === 4) {
          ctx.save();
          ctx.strokeStyle = "#22c55e";
          ctx.lineWidth = 3.5;
          ctx.strokeRect(st.template_box[0], st.template_box[1], st.template_box[2], st.template_box[3]);
          ctx.fillStyle = "rgba(34, 197, 94, 0.16)";
          ctx.fillRect(st.template_box[0], st.template_box[1], st.template_box[2], st.template_box[3]);
          ctx.restore();
        }
        // 点击十字准星
        ctx.save();
        ctx.strokeStyle = "#ef4444";
        ctx.fillStyle = "#ef4444";
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.arc(st.click_x, st.click_y, 11, 0, Math.PI * 2);
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(st.click_x, st.click_y, 3.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }

    // 拖框重裁或滑动指示线
    if (state.dragStart && state.dragCurrent) {
      ctx.save();
      if (state.recropMode) {
        const x = Math.min(state.dragStart.x, state.dragCurrent.x);
        const y = Math.min(state.dragStart.y, state.dragCurrent.y);
        const w = Math.abs(state.dragCurrent.x - state.dragStart.x);
        const h = Math.abs(state.dragCurrent.y - state.dragStart.y);
        ctx.strokeStyle = "#facc15";
        ctx.lineWidth = 3;
        ctx.fillStyle = "rgba(250, 204, 21, 0.22)";
        ctx.fillRect(x, y, w, h);
        ctx.strokeRect(x, y, w, h);
      } else {
        ctx.strokeStyle = "#60a5fa";
        ctx.lineWidth = 4;
        ctx.beginPath();
        ctx.moveTo(state.dragStart.x, state.dragStart.y);
        ctx.lineTo(state.dragCurrent.x, state.dragCurrent.y);
        ctx.stroke();
      }
      ctx.restore();
    }

    // 点击水波纹反馈
    const now = performance.now();
    state.ripples = state.ripples.filter((r) => now - r.t < 420);
    state.ripples.forEach((r) => {
      const p = (now - r.t) / 420;
      ctx.save();
      ctx.strokeStyle = `rgba(250, 204, 21, ${1 - p})`;
      ctx.lineWidth = 4;
      ctx.beginPath();
      ctx.arc(r.x, r.y, 10 + p * 36, 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    });

    // 单步「仅识别」实时测图叠框（借鉴 MaaDebugger / MPE）
    if (state.probeOverlay && now < state.probeOverlay.until) {
      const po = state.probeOverlay;
      ctx.save();
      if (po.roi && po.roi.length === 4) {
        ctx.strokeStyle = "#38bdf8";
        ctx.lineWidth = 2.5;
        ctx.setLineDash([8, 5]);
        ctx.strokeRect(po.roi[0], po.roi[1], po.roi[2], po.roi[3]);
        ctx.setLineDash([]);
      }
      (po.all_boxes || []).forEach((it) => {
        if (it.box && it.box.length === 4) {
          ctx.strokeStyle = "rgba(250, 204, 21, 0.7)";
          ctx.lineWidth = 2;
          ctx.strokeRect(it.box[0], it.box[1], it.box[2], it.box[3]);
        }
      });
      if (po.hit && po.box && po.box.length === 4 && po.box[2] > 0) {
        ctx.strokeStyle = "#22c55e";
        ctx.fillStyle = "rgba(34, 197, 94, 0.22)";
        ctx.lineWidth = 4;
        ctx.fillRect(po.box[0], po.box[1], po.box[2], po.box[3]);
        ctx.strokeRect(po.box[0], po.box[1], po.box[2], po.box[3]);
        ctx.fillStyle = "#16a34a";
        ctx.fillRect(po.box[0], Math.max(0, po.box[1] - 26), 195, 24);
        ctx.fillStyle = "#fff";
        ctx.font = "bold 14px sans-serif";
        ctx.fillText(`✔ ${po.algorithm} 分:${po.score} (${po.elapsed_ms}ms)`, po.box[0] + 6, Math.max(17, po.box[1] - 8));
      }
      ctx.restore();
    }
  }

  function eventToCanvasXY(e) {
    const rect = canvas.getBoundingClientRect();
    const sx = canvas.width / rect.width;
    const sy = canvas.height / rect.height;
    return {
      x: Math.max(0, Math.min(canvas.width - 1, Math.round((e.clientX - rect.left) * sx))),
      y: Math.max(0, Math.min(canvas.height - 1, Math.round((e.clientY - rect.top) * sy))),
    };
  }

  canvas.addEventListener("mousemove", (e) => {
    if (!canvas.width) return;
    const pt = eventToCanvasXY(e);
    $("coordBadge").textContent = `${pt.x}, ${pt.y}`;
    if (state.dragStart) {
      state.dragCurrent = pt;
      drawCanvas();
    }
  });

  canvas.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || !canvas.width) return;
    const pt = eventToCanvasXY(e);
    state.dragStart = pt;
    state.dragCurrent = pt;
    state.dragTime = performance.now();
  });

  canvas.addEventListener("mouseup", async (e) => {
    if (e.button !== 0 || !state.dragStart) return;
    const start = state.dragStart;
    const end = eventToCanvasXY(e);
    const dur = Math.round(performance.now() - state.dragTime);
    state.dragStart = null;
    state.dragCurrent = null;

    // 1. 手动拖框重裁素材模式
    if (state.recropMode && state.inspectStepId) {
      const x = Math.min(start.x, end.x);
      const y = Math.min(start.y, end.y);
      const w = Math.abs(end.x - start.x);
      const h = Math.abs(end.y - start.y);
      if (w < 16 || h < 16) {
        toast("框选区域太小，请拖动拉出一个按钮大小的矩形框");
        drawCanvas();
        return;
      }
      try {
        const res = await api("/api/steps/recrop", "POST", {
          step_id: state.inspectStepId,
          box: [x, y, w, h],
        });
        state.steps = res.steps;
        state.recropMode = false;
        $("btnToggleRecrop").textContent = "✂️ 拖框重裁素材";
        renderSteps();
        drawCanvas();
        addLog(`步骤素材重裁完成，原生 TemplateMatch 自检分: ${res.step.confidence}`, "ok");
        toast(`重裁完成！匹配分 ${(res.step.confidence * 100).toFixed(0)}%`);
      } catch (err) {
        toast(err.message);
      }
      return;
    }

    if (state.inspectStepId) return; // 预览静态截图时不误发点击

    // 2. 卡住接管补录模式
    if (state.takeoverMode) {
      state.ripples.push({ x: end.x, y: end.y, t: performance.now() });
      try {
        const res = await api("/api/takeover/click", "POST", { x: end.x, y: end.y });
        state.takeoverMode = false;
        state.steps = res.steps;
        updateControlsUI();
        renderSteps();
        addLog(`已接管补录全局容错节点「${res.guard_step.name}」([JumpBack])，可直接重新点「一键试跑」！`, "ok");
        toast("已补录为全局容错分支！可再次试跑验证");
      } catch (err) {
        toast(err.message);
      }
      return;
    }

    if (!state.connected || state.verifying) return;

    // 3. 正常透传操作（兼录制）
    const dist = Math.hypot(end.x - start.x, end.y - start.y);
    state.ripples.push({ x: end.x, y: end.y, t: performance.now() });
    drawCanvas();

    try {
      if (dist >= 32) {
        await api("/api/action", "POST", {
          action_type: "Swipe",
          x: start.x, y: start.y, x2: end.x, y2: end.y,
          duration_ms: Math.max(200, Math.min(1200, dur)),
        });
      } else if (dur >= 650) {
        await api("/api/action", "POST", {
          action_type: "LongPress",
          x: start.x, y: start.y,
          duration_ms: Math.min(3000, dur),
        });
      } else {
        await api("/api/action", "POST", {
          action_type: "Click",
          x: start.x, y: start.y,
        });
      }
    } catch (err) {
      addLog(`操作发送失败: ${err.message}`, "err");
    }
  });

  // =========================================================================
  // 设备扫描与连接
  // =========================================================================
  document.querySelectorAll("#connModeTabs .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.connMode = btn.dataset.mode;
      document.querySelectorAll("#connModeTabs .tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      $("connControlsAdb").classList.toggle("hidden", state.connMode !== "adb");
      $("connControlsWin32").classList.toggle("hidden", state.connMode !== "win32");
      $("connControlsDemo").classList.toggle("hidden", state.connMode !== "demo");
    });
  });

  async function scanAdb() {
    try {
      const res = await api("/api/devices/adb");
      state.adbDevices = res.devices || [];
      const sel = $("selectAdb");
      sel.innerHTML = "";
      if (!state.adbDevices.length) {
        const o = document.createElement("option");
        o.textContent = "未发现运行中的模拟器（可先启动 MuMu / 雷电 或切到「演示靶场」）";
        o.value = "";
        sel.appendChild(o);
      } else {
        state.adbDevices.forEach((d, idx) => {
          const o = document.createElement("option");
          o.value = String(idx);
          o.textContent = `${d.name} (${d.address})${d.has_extras ? " · 高速截屏" : ""}`;
          sel.appendChild(o);
        });
        addLog(`发现 ${state.adbDevices.length} 台 ADB 模拟器设备`, "ok");
      }
    } catch (err) {
      addLog(`扫描模拟器失败: ${err.message}`, "err");
    }
  }

  async function scanWin32() {
    try {
      const q = encodeURIComponent($("win32Filter").value.trim());
      const res = await api(`/api/devices/win32?q=${q}`);
      state.win32Windows = res.windows || [];
      const sel = $("selectWin32");
      sel.innerHTML = "";
      if (!state.win32Windows.length) {
        const o = document.createElement("option");
        o.textContent = "未发现符合条件的可见窗口";
        o.value = "";
        sel.appendChild(o);
      } else {
        state.win32Windows.forEach((w, idx) => {
          const o = document.createElement("option");
          o.value = String(idx);
          o.textContent = `${w.title} (${w.width}x${w.height})`;
          sel.appendChild(o);
        });
        addLog(`扫描到 ${state.win32Windows.length} 个桌面窗口`, "ok");
      }
    } catch (err) {
      addLog(`扫描窗口失败: ${err.message}`, "err");
    }
  }

  $("btnScanAdb").onclick = scanAdb;
  $("btnScanWin32").onclick = scanWin32;

  $("btnConnectAdb").onclick = async () => {
    const idx = $("selectAdb").value;
    if (idx === "" || !state.adbDevices[Number(idx)]) {
      return toast("请先扫描并选择一个模拟器设备");
    }
    const dev = state.adbDevices[Number(idx)];
    try {
      addLog(`正在连接模拟器 ${dev.name} (${dev.address})...`);
      await api("/api/connect", "POST", {
        type: "adb",
        adb_path: dev.adb_path,
        address: dev.address,
        config: dev.config,
      });
      exitInspectMode();
      await refreshStatus();
      addLog(`模拟器连接成功 (${state.status.controller.width}x${state.status.controller.height})`, "ok");
      toast("连接成功！现在可以点击红色「开始录制」");
    } catch (err) {
      addLog(`连接失败: ${err.message}`, "err");
      toast(err.message);
    }
  };

  $("btnConnectWin32").onclick = async () => {
    const idx = $("selectWin32").value;
    if (idx === "" || !state.win32Windows[Number(idx)]) {
      return toast("请先扫描并选择一个 PC 游戏窗口");
    }
    const win = state.win32Windows[Number(idx)];
    try {
      addLog(`正在挂载 PC 窗口「${win.title}」...`);
      await api("/api/connect", "POST", {
        type: "win32",
        hwnd: win.hwnd,
        title: win.title,
        win32_preset: $("selectWin32Preset").value,
      });
      exitInspectMode();
      await refreshStatus();
      addLog(`PC 窗口连接成功 (${state.status.controller.width}x${state.status.controller.height})`, "ok");
      toast("窗口连接成功！可直接点击左侧画面或开启外挂监听录制");
    } catch (err) {
      addLog(`窗口连接失败: ${err.message}`, "err");
      toast(err.message);
    }
  };

  $("btnConnectDemo").onclick = async () => {
    try {
      await api("/api/connect", "POST", {
        type: "demo",
        simulate_lag: $("chkDemoLag").checked,
        inject_popup: $("chkDemoPopup").checked,
      });
      exitInspectMode();
      await refreshStatus();
      addLog("已启动离线演示游戏靶场：点击「开始录制」，依次点按钮领完奖励即可体验全流程！", "ok");
      toast("演示靶场已启动！");
    } catch (err) {
      toast(err.message);
    }
  };

  const doDisconnect = async () => {
    await api("/api/disconnect", "POST", {});
    await refreshStatus();
    addLog("已断开设备连接");
  };
  $("btnDisconnectAdb").onclick = doDisconnect;
  $("btnDisconnectWin32").onclick = doDisconnect;

  async function syncDemoFlags(reset = false) {
    if (state.status?.controller?.type !== "demo") return;
    await api("/api/demo/control", "POST", {
      simulate_lag: $("chkDemoLag").checked,
      popup_active: $("chkDemoPopup").checked,
      reset,
    });
    if (reset) addLog("演示游戏已重置回主页", "ok");
  }
  $("chkDemoLag").onchange = () => syncDemoFlags(false);
  $("chkDemoPopup").onchange = () => syncDemoFlags(false);
  $("btnResetDemo").onclick = () => syncDemoFlags(true);

  // =========================================================================
  // 录制、停止自动分析、试跑
  // =========================================================================
  $("btnRecordToggle").onclick = async () => {
    try {
      if (!state.recording) {
        exitInspectMode();
        state.takeoverMode = false;
        const res = await api("/api/record/start", "POST", {
          create_new: true,
          task_name: $("inpTaskName").value.trim() || "DailyAutoTask",
          task_label: $("inpTaskLabel").value.trim() || "录制任务",
          use_external_monitor: $("chkExtHook").checked,
        });
        state.recording = true;
        state.currentTaskNum = 1;
        $("recCount").textContent = "0";
        updateControlsUI();
        addLog(`开始监管录制 (会话 ${res.session_id})，连续做多个日常时可随时点「切分下一任务」（不点也会在回主页时自动拆）！`, "warn");
      } else {
        $("btnRecordToggle").disabled = true;
        $("btnRecordToggle").textContent = "⏳ 正在自动识别 OCR / 抠图 / 拆分多任务...";
        addLog("录制已停止，正在用 MaaFramework 原生引擎自动分析素材与任务拆分...");
        const res = await api("/api/record/stop", "POST", {});
        state.recording = false;
        await refreshStatus();
        const sm = res.summary || {};
        addLog(
          `分析完成！拆分为 ${sm.task_count || 1} 个任务共 ${sm.step_count || 0} 步（OCR ${sm.ocr_steps || 0} / 抠图 ${sm.template_steps || 0} / 折叠卡顿连点 ${sm.merged_lag_clicks || 0} 次）`,
          "ok"
        );
        toast(`自动识别完成：${sm.task_count || 1} 个任务项，共 ${sm.step_count || 0} 步！`);
      }
    } catch (err) {
      addLog(`录制操作失败: ${err.message}`, "err");
      toast(err.message);
      await refreshStatus();
    }
  };

  $("btnMarkNextTask").onclick = async () => {
    try {
      const label = prompt("可选：输入下一个子任务的中文名（直接回车按默认自动命名）", "") ?? "";
      const res = await api("/api/record/next_task", "POST", { label });
      state.currentTaskNum = res.task_number || state.currentTaskNum + 1;
      updateControlsUI();
      addLog(`已切入第 ${state.currentTaskNum} 个任务段${res.task_group_hint ? `「${res.task_group_hint}」` : ""}，请继续操作下一项日常！`, "ok");
      toast(`已切入第 ${state.currentTaskNum} 个子任务`);
    } catch (err) {
      toast(err.message);
    }
  };

  $("btnVerifyToggle").onclick = async () => {
    try {
      if (!state.verifying) {
        exitInspectMode();
        state.takeoverMode = false;
        state.stepRunState = {};
        renderSteps();
        await api("/api/verify/start", "POST", {
          anti_lag_profile: $("selectAntiLag").value,
          task_name: $("inpTaskName").value.trim(),
          task_label: $("inpTaskLabel").value.trim(),
        });
        state.verifying = true;
        updateControlsUI();
        addLog("开始一键试跑验证（已启用抗卡顿自动复点状态机）...", "warn");
      } else {
        await api("/api/verify/stop", "POST", {});
        addLog("已发送停止试跑信号");
      }
    } catch (err) {
      addLog(`试跑失败: ${err.message}`, "err");
      toast(err.message);
    }
  };

  $("btnCancelTakeover").onclick = () => {
    state.takeoverMode = false;
    updateControlsUI();
  };

  // =========================================================================
  // 步骤卡片渲染与微调
  // =========================================================================
  function updateSummary(sm) {
    const bar = $("summaryBar");
    if (!state.steps.length) {
      bar.innerHTML = `<span>暂无录制步骤，请先在左侧点「开始录制」玩一遍流程。</span>`;
      return;
    }
    const ocr = state.steps.filter((s) => s.recognition_type === "OCR").length;
    const tpl = state.steps.filter((s) => s.recognition_type === "TemplateMatch").length;
    const guards = state.steps.filter((s) => s.is_global_guard).length;
    const merged = sm?.merged_lag_clicks || state.steps.reduce((a, b) => a + (b.merged_lag_clicks || 0), 0);
    bar.innerHTML = `
      <span>📁 任务项: <strong>${state.tasks.length || 1}</strong></span>
      <span>总计 <strong>${state.steps.length}</strong> 步</span>
      <span>🔤 OCR: <strong>${ocr}</strong></span>
      <span>🖼️ 图标抠图: <strong>${tpl}</strong></span>
      <span>🛡️ 弹窗容错: <strong>${guards}</strong></span>
      ${merged ? `<span style="color:#86efac">✨ 已自动折叠 ${merged} 次卡顿连点</span>` : ""}
    `;
  }

  function renderSteps() {
    $("stepBadge").textContent = String(state.steps.length);
    const list = $("stepList");
    if (!state.steps.length) {
      list.innerHTML = `<div class="empty-steps">录制停止后，系统会自动：<br/>1. 折叠网络卡顿导致的重复点击<br/>2. 优先用原生 OCR 识别按钮文字（免抠图）<br/>3. 纯图标按钮自动抠图 + 自检去重<br/>4. 自动按回主页/分段拆分多个独立日常任务项</div>`;
      return;
    }

    const sid = encodeURIComponent(state.status?.session?.session_id || "");
    list.innerHTML = "";

    const tasks = state.tasks.length
      ? state.tasks
      : [{ task_id: "task_01", order: 1, name: $("inpTaskName").value || "DailyTask", label: $("inpTaskLabel").value || "日常任务", group: "daily", enabled: true }];

    const mainSteps = state.steps.filter((s) => !s.is_global_guard);
    const guardSteps = state.steps.filter((s) => s.is_global_guard);
    const validTids = new Set(tasks.map((t) => t.task_id));

    const renderStepCard = (st, globalIdx, posInGroup) => {
      const card = document.createElement("div");
      const runCls = state.stepRunState[st.step_id] || "";
      card.className = [
        "step-card",
        state.inspectStepId === st.step_id ? "selected" : "",
        st.is_global_guard ? "guard" : "",
        !st.enabled ? "disabled" : "",
        runCls,
      ].filter(Boolean).join(" ");

      const recoBadge =
        st.recognition_type === "OCR"
          ? `<span class="badge ocr">🔤 OCR: ${escapeHtml(st.expected_text)}</span>`
          : st.recognition_type === "TemplateMatch"
          ? `<span class="badge tpl">🖼️ 图标模板</span>`
          : st.recognition_type === "FeatureMatch"
          ? `<span class="badge feat">✨ 特征匹配</span>`
          : st.recognition_type === "ColorMatch"
          ? `<span class="badge color">🎨 颜色匹配</span>`
          : `<span class="badge direct">🎯 坐标 ${st.action_type}</span>`;

      const thumbHtml = st.template_file
        ? `<img class="tpl-thumb" src="/api/session/file/templates/${encodeURIComponent(st.template_file)}?sid=${sid}&v=${Date.now()}" alt="tpl" />`
        : "";

      const scoreHtml = st.confidence ? `<span class="badge score">${Math.round(st.confidence * 100)}%</span>` : "";
      const gmaskHtml = st.green_mask ? `<span class="badge gmask">🟢 绿幕去背</span>` : "";
      const varCnt = (st.extra_templates?.length || 0) + (st.extra_expected_texts?.length || 0);
      const varHtml = varCnt ? `<span class="badge var">+${varCnt}变体</span>` : "";
      const guardHtml = st.is_global_guard ? `<span class="badge guard">🛡️ 全局容错 [JumpBack]</span>` : "";
      const lagHtml = st.merged_lag_clicks ? `<span class="badge lag">已折叠${st.merged_lag_clicks}次卡顿复点</span>` : "";
      const warnHtml = (st.warnings || []).map((w) => `<div class="step-warn">⚠ ${escapeHtml(w)}</div>`).join("");
      const splitBtnHtml = !st.is_global_guard && posInGroup > 0
        ? `<button class="mini-btn btn-split-here" title="将此步及后续拆成独立的新任务项">✂️ 拆新任务</button>`
        : "";
      const resumeBtnHtml = !st.is_global_guard
        ? `<button class="mini-btn btn-resume-here" title="从此步开始继续试跑后续步骤" ${!state.connected || state.verifying ? "disabled" : ""}>▶ 从此续跑</button>`
        : "";

      card.innerHTML = `
        <div class="step-top">
          <input type="checkbox" class="chk-enable" ${st.enabled ? "checked" : ""} title="启用/禁用此步" />
          <span class="step-num">${st.is_global_guard ? "护" : posInGroup + 1}</span>
          <input class="step-name-input" value="${escapeHtml(st.name)}" />
        </div>
        <div class="step-mid">
          ${thumbHtml}
          <div class="step-info">
            <div class="badges">${recoBadge}${scoreHtml}${gmaskHtml}${varHtml}${guardHtml}${lagHtml}</div>
            <div class="step-desc" title="${escapeHtml(st.desc)}">${escapeHtml(st.desc || `${st.action_type} (${st.click_x}, ${st.click_y})`)}</div>
            ${warnHtml}
          </div>
        </div>
        <div class="step-actions">
          <div class="step-btn-group">
            <button class="mini-btn btn-probe" title="仅识别不点击：立刻测试当前实况画面能否命中及分数">🎯 测画面</button>
            <button class="mini-btn btn-inspect">👁️ 截图/重裁</button>
            ${resumeBtnHtml}
            ${splitBtnHtml}
            <button class="mini-btn btn-guard ${st.is_global_guard ? "active" : ""}">${st.is_global_guard ? "取消容错" : "设为容错"}</button>
            <button class="mini-btn btn-adv">微调</button>
          </div>
          <div class="step-btn-group">
            <button class="mini-btn btn-up" title="上移">↑</button>
            <button class="mini-btn btn-down" title="下移">↓</button>
            <button class="mini-btn btn-del" title="删除">🗑️</button>
          </div>
        </div>
        <div class="step-adv hidden">
          <label>识别方式
            <select class="input adv-reco">
              <option value="OCR" ${st.recognition_type === "OCR" ? "selected" : ""}>OCR 文字</option>
              <option value="TemplateMatch" ${st.recognition_type === "TemplateMatch" ? "selected" : ""}>TemplateMatch 图标</option>
              <option value="FeatureMatch" ${st.recognition_type === "FeatureMatch" ? "selected" : ""}>FeatureMatch 特征(抗流光)</option>
              <option value="ColorMatch" ${st.recognition_type === "ColorMatch" ? "selected" : ""}>ColorMatch 颜色(开关/红点)</option>
              <option value="DirectHit" ${st.recognition_type === "DirectHit" ? "selected" : ""}>DirectHit 坐标</option>
            </select>
          </label>
          <label>OCR 期望文本
            <input class="input adv-text" value="${escapeHtml(st.expected_text || "")}" />
          </label>
          <label>匹配阈值 (0.5~0.95)
            <input class="input adv-thresh" type="number" step="0.05" min="0.3" max="0.99" value="${st.threshold || 0.8}" />
          </label>
          <label>后置等待 (ms)
            <input class="input adv-delay" type="number" step="100" min="200" max="10000" value="${st.post_delay_ms || 1000}" />
          </label>
          <div class="adv-tools">
            <button class="mini-btn btn-gmask ${st.green_mask ? "active" : ""}">${st.green_mask ? "♻️ 还原原图(关绿幕)" : "🟢 一键绿幕去背"}</button>
            <button class="mini-btn btn-sample-color">🎨 一键吸色转 ColorMatch</button>
            <button class="mini-btn btn-add-variant" title="当游戏换服/换皮肤时，从当前实况画面追加一个兼容变体">➕ 追加当前画面变体</button>
          </div>
        </div>
      `;

      card.querySelector(".chk-enable").onchange = (e) => {
        st.enabled = e.target.checked;
        saveStepsQuiet();
        renderSteps();
      };
      card.querySelector(".step-name-input").onchange = (e) => {
        st.name = e.target.value.trim() || st.name;
        saveStepsQuiet();
      };
      card.querySelector(".btn-probe").onclick = async () => {
        try {
          const res = await api("/api/steps/probe", "POST", { step_id: st.step_id, use_live: state.connected && !state.inspectStepId });
          const p = res.probe;
          state.probeOverlay = { ...p, until: performance.now() + 4500 };
          drawCanvas();
          if (p.hit) {
            addLog(`🎯 测图命中「${st.name}」[${p.algorithm}] 分=${p.score} 耗时=${p.elapsed_ms}ms 框=${JSON.stringify(p.box)}`, "ok");
            toast(`✔ 命中！分=${p.score} (${p.elapsed_ms}ms)`);
          } else {
            addLog(`🎯 测图未命中「${st.name}」[${p.algorithm}] 耗时=${p.elapsed_ms}ms ${p.error || ""}`, "warn");
            toast(`✖ 当前画面未命中 (${p.algorithm})`);
          }
        } catch (err) {
          toast(err.message);
        }
      };
      card.querySelector(".btn-inspect").onclick = () => enterInspectMode(st);
      const resumeBtn = card.querySelector(".btn-resume-here");
      if (resumeBtn) {
        resumeBtn.onclick = async () => {
          try {
            exitInspectMode();
            state.takeoverMode = false;
            state.stepRunState = {};
            renderSteps();
            await api("/api/verify/start", "POST", {
              anti_lag_profile: $("selectAntiLag").value,
              start_step_id: st.step_id,
            });
            state.verifying = true;
            updateControlsUI();
            addLog(`▶ 从步骤「${st.name}」开始续跑后续流程...`, "warn");
          } catch (err) {
            toast(err.message);
          }
        };
      }
      card.querySelector(".btn-gmask").onclick = async () => {
        try {
          const enable = !st.green_mask;
          const res = await api("/api/steps/green_mask", "POST", { step_id: st.step_id, enable });
          state.steps = res.steps;
          renderSteps();
          const sc = res.probe?.score ?? "";
          addLog(
            enable
              ? `🟢 已为「${st.name}」开启自动绿幕去背 (涂绿 ${Math.round((res.masked_ratio || 0) * 100)}%，复验分 ${sc})`
              : `♻️ 已还原「${st.name}」原始模板图`,
            "ok"
          );
          toast(enable ? `已开启绿幕去背 (复验分 ${sc})` : "已还原原图");
        } catch (err) {
          toast(err.message);
        }
      };
      card.querySelector(".btn-sample-color").onclick = async () => {
        try {
          const res = await api("/api/steps/sample_color", "POST", { step_id: st.step_id, use_live: false });
          state.steps = res.steps;
          renderSteps();
          addLog(`🎨 已自动采样「${st.name}」主色并切换为 ColorMatch (命中=${res.probe?.hit})`, "ok");
          toast("已自动取色并切换为 ColorMatch！");
        } catch (err) {
          toast(err.message);
        }
      };
      card.querySelector(".btn-add-variant").onclick = async () => {
        try {
          const res = await api("/api/steps/add_variant", "POST", { step_id: st.step_id });
          state.steps = res.steps;
          renderSteps();
          addLog(`➕ 已为「${st.name}」追加变体 (${res.added_type}: ${res.added_value})`, "ok");
          toast(`已追加变体：${res.added_value}`);
        } catch (err) {
          toast(err.message);
        }
      };
      const splitBtn = card.querySelector(".btn-split-here");
      if (splitBtn) {
        splitBtn.onclick = async () => {
          try {
            const lbl = prompt("输入拆出的新子任务中文名称（可留空自动命名）", "") ?? "";
            const res = await api("/api/tasks/split_at", "POST", { step_id: st.step_id, label: lbl });
            state.tasks = res.tasks;
            state.steps = res.steps;
            renderSteps();
            updateSummary();
            toast(`已拆出新任务项！当前共 ${state.tasks.length} 个独立任务`);
          } catch (err) {
            toast(err.message);
          }
        };
      }
      card.querySelector(".btn-guard").onclick = () => {
        st.is_global_guard = !st.is_global_guard;
        saveStepsQuiet();
        renderSteps();
        updateSummary();
      };
      card.querySelector(".btn-adv").onclick = () => {
        card.querySelector(".step-adv").classList.toggle("hidden");
      };
      card.querySelector(".adv-reco").onchange = (e) => {
        st.recognition_type = e.target.value;
        saveStepsQuiet();
        renderSteps();
      };
      card.querySelector(".adv-text").onchange = (e) => {
        st.expected_text = e.target.value.trim();
        saveStepsQuiet();
        renderSteps();
      };
      card.querySelector(".adv-thresh").onchange = (e) => {
        st.threshold = parseFloat(e.target.value) || 0.8;
        saveStepsQuiet();
      };
      card.querySelector(".adv-delay").onchange = (e) => {
        st.post_delay_ms = parseInt(e.target.value, 10) || 1000;
        saveStepsQuiet();
      };
      card.querySelector(".btn-up").onclick = () => {
        if (globalIdx === 0) return;
        [state.steps[globalIdx - 1], state.steps[globalIdx]] = [state.steps[globalIdx], state.steps[globalIdx - 1]];
        saveStepsQuiet();
        renderSteps();
      };
      card.querySelector(".btn-down").onclick = () => {
        if (globalIdx >= state.steps.length - 1) return;
        [state.steps[globalIdx + 1], state.steps[globalIdx]] = [state.steps[globalIdx], state.steps[globalIdx + 1]];
        saveStepsQuiet();
        renderSteps();
      };
      card.querySelector(".btn-del").onclick = () => {
        state.steps.splice(globalIdx, 1);
        if (state.inspectStepId === st.step_id) exitInspectMode();
        saveStepsQuiet();
        renderSteps();
        updateSummary();
        updateControlsUI();
      };

      return card;
    };

    // 按子任务分组渲染
    tasks.forEach((tk, tIdx) => {
      const segSteps = mainSteps.filter(
        (s) => s.task_id === tk.task_id || (tIdx === 0 && !validTids.has(s.task_id))
      );
      const hdr = document.createElement("div");
      hdr.className = "task-group-header";
      hdr.innerHTML = `
        <div class="tg-top">
          <input type="checkbox" class="tg-enable" ${tk.enabled ? "checked" : ""} title="导出/试跑时是否包含此任务" />
          <span class="tg-badge">📁 任务 ${tIdx + 1}</span>
          <input class="tg-input id" value="${escapeHtml(tk.name)}" title="英文/拼音任务ID" />
          <input class="tg-input lbl" value="${escapeHtml(tk.label)}" title="客户端显示的中文任务名" />
        </div>
        <div class="tg-actions">
          <span>含 ${segSteps.length} 个步骤</span>
          <div style="display:flex;gap:5px">
            <button class="mini-btn tg-run-one" ${!state.connected || state.verifying || !segSteps.length ? "disabled" : ""}>▶ 仅试跑此项</button>
            ${tIdx > 0 ? `<button class="mini-btn tg-merge">🔗 合并到上组</button>` : ""}
          </div>
        </div>
      `;
      hdr.querySelector(".tg-enable").onchange = (e) => {
        tk.enabled = e.target.checked;
        saveTasksQuiet();
      };
      hdr.querySelector(".tg-input.id").onchange = (e) => {
        tk.name = e.target.value.trim() || tk.name;
        saveTasksQuiet();
      };
      hdr.querySelector(".tg-input.lbl").onchange = (e) => {
        tk.label = e.target.value.trim() || tk.label;
        saveTasksQuiet();
      };
      hdr.querySelector(".tg-run-one").onclick = async () => {
        try {
          exitInspectMode();
          state.takeoverMode = false;
          state.stepRunState = {};
          renderSteps();
          await api("/api/verify/start", "POST", {
            anti_lag_profile: $("selectAntiLag").value,
            only_task_id: tk.task_id,
          });
          state.verifying = true;
          updateControlsUI();
          addLog(`开始单独试跑子任务「${tk.label}」(${tk.name})...`, "warn");
        } catch (err) {
          toast(err.message);
        }
      };
      const mergeBtn = hdr.querySelector(".tg-merge");
      if (mergeBtn) {
        mergeBtn.onclick = async () => {
          try {
            const res = await api("/api/tasks/merge_prev", "POST", { task_id: tk.task_id });
            state.tasks = res.tasks;
            state.steps = res.steps;
            renderSteps();
            updateSummary();
            toast("已合并到上一个任务项");
          } catch (err) {
            toast(err.message);
          }
        };
      }
      list.appendChild(hdr);

      segSteps.forEach((st, pIdx) => {
        const gIdx = state.steps.indexOf(st);
        list.appendChild(renderStepCard(st, gIdx, pIdx));
      });
    });

    // 全局弹窗容错区
    if (guardSteps.length) {
      const gh = document.createElement("div");
      gh.className = "task-group-header guard-header";
      gh.innerHTML = `<div class="tg-top"><span class="tg-badge" style="background:#d97706">🛡️ 全局共享弹窗容错 (${guardSteps.length})</span><span style="font-size:11.5px;color:#fde68a">所有子任务自动共用 [JumpBack]</span></div>`;
      list.appendChild(gh);
      guardSteps.forEach((st, pIdx) => {
        list.appendChild(renderStepCard(st, state.steps.indexOf(st), pIdx));
      });
    }
  }

  async function saveTasksQuiet() {
    try {
      await api("/api/tasks/save", "POST", { tasks: state.tasks, steps: state.steps });
    } catch (err) {
      toast(`保存任务分组失败: ${err.message}`);
    }
  }

  async function saveStepsQuiet() {
    try {
      await api("/api/steps/save", "POST", { steps: state.steps });
    } catch (err) {
      toast(`保存失败: ${err.message}`);
    }
  }

  function enterInspectMode(st) {
    state.inspectStepId = st.step_id;
    state.recropMode = false;
    $("btnToggleRecrop").textContent = "✂️ 拖框重裁素材";
    $("inspectBanner").classList.remove("hidden");
    $("inspectTitle").textContent = `预览步骤：${st.name}（绿框=素材/文字，蓝虚线=ROI，红点=点击位置）`;
    const sid = encodeURIComponent(state.status?.session?.session_id || "");
    state.inspectImg = new Image();
    state.inspectImg.onload = () => {
      updateControlsUI();
      drawCanvas();
    };
    state.inspectImg.src = `/api/session/file/${st.pre_frame_file}?sid=${sid}&t=${Date.now()}`;
    renderSteps();
  }

  function exitInspectMode() {
    state.inspectStepId = null;
    state.recropMode = false;
    $("inspectBanner").classList.add("hidden");
    updateControlsUI();
    drawCanvas();
    renderSteps();
  }

  $("btnBackLive").onclick = exitInspectMode;
  $("btnToggleRecrop").onclick = () => {
    state.recropMode = !state.recropMode;
    $("btnToggleRecrop").textContent = state.recropMode ? "🖱️ 请在下方图上拖拉矩形框..." : "✂️ 拖框重裁素材";
    if (state.recropMode) toast("请在左侧截图上按住鼠标左键，拖拉框选按钮图案");
  };

  // 元信息自动保存
  const saveMeta = async () => {
    const patch = {
      task_name: $("inpTaskName").value.trim() || "AutoTask",
      task_label: $("inpTaskLabel").value.trim() || "录制任务",
      anti_lag_profile: $("selectAntiLag").value,
    };
    $("expTaskName").value = patch.task_name;
    $("expTaskLabel").value = patch.task_label;
    await api("/api/session/meta", "POST", patch).catch(() => {});
  };
  $("inpTaskName").onchange = saveMeta;
  $("inpTaskLabel").onchange = saveMeta;
  $("selectAntiLag").onchange = saveMeta;

  $("btnAutoSplit").onclick = async () => {
    try {
      const res = await api("/api/tasks/autosplit", "POST", {});
      state.tasks = res.tasks || [];
      state.steps = res.steps || [];
      renderSteps();
      updateSummary();
      const n = state.tasks.length;
      const mode = res.split_info?.mode || "single";
      addLog(`智能多任务拆分完成：共识别 ${n} 个独立任务（依据: ${mode}）`, "ok");
      toast(n > 1 ? `已自动拆分为 ${n} 个独立任务！` : "未检测到回主页循环，也可在任意步骤点「✂️ 从此步拆新任务」手动拆");
    } catch (err) {
      toast(err.message);
    }
  };

  $("btnReanalyze").onclick = async () => {
    try {
      const res = await api("/api/analyze/rerun", "POST", {});
      await refreshStatus();
      toast(`重新识别完成：${res.summary?.step_count || 0} 步`);
    } catch (err) {
      toast(err.message);
    }
  };

  $("btnVlmRefine").onclick = async () => {
    try {
      addLog("正在调用联网多模态 AI 润色节点语义...");
      const res = await api("/api/analyze/vlm", "POST", {});
      state.steps = res.steps || state.steps;
      renderSteps();
      addLog(res.message, "ok");
      toast(res.message);
    } catch (err) {
      addLog(`AI 润色失败: ${err.message}`, "err");
      toast(err.message);
    }
  };

  // =========================================================================
  // 右侧 Tab 与导出
  // =========================================================================
  document.querySelectorAll(".rtab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const name = tab.dataset.tab;
      document.querySelectorAll(".rtab").forEach((t) => t.classList.toggle("active", t === tab));
      $("tabSteps").classList.toggle("hidden", name !== "steps");
      $("tabExport").classList.toggle("hidden", name !== "export");
    });
  });

  function syncExportDefaults() {
    const cfg = state.status?.config || {};
    $("rowExpGroup").classList.toggle("hidden", state.exportMode !== "maapcr");
    $("rowExpSplitFiles").classList.toggle("hidden", state.exportMode !== "maapcr");
    $("rowExpVerify").classList.toggle("hidden", state.exportMode !== "maapcr");
    $("rowExpRegister").classList.toggle("hidden", state.exportMode === "new_project");
    $("rowExpProjectName").classList.toggle("hidden", state.exportMode !== "new_project");
    $("rowExpCopyOcr").classList.toggle("hidden", state.exportMode !== "new_project");

    if (state.exportMode === "maapcr") {
      $("lblExpTargetDir").textContent = "目标 MaaPCR 目录（填真实项目目录则无损合入，留空则导出独立包）";
      if (!$("expTargetDir").dataset.userEdited) $("expTargetDir").value = cfg.default_maapcr_dir || "";
    } else if (state.exportMode === "m9a") {
      $("lblExpTargetDir").textContent = "目标 M9A / 任意 MaaFramework 项目目录（自动识别布局，留空导出独立包）";
      if (!$("expTargetDir").dataset.userEdited) $("expTargetDir").value = "";
    } else {
      $("lblExpTargetDir").textContent = "新建项目父目录（留空则生成在 MaaFlowStudio/exports/ 下）";
      if (!$("expTargetDir").dataset.userEdited) $("expTargetDir").value = "";
    }
    inspectProjectPath();
  }

  async function inspectProjectPath() {
    const dir = $("expTargetDir").value.trim();
    const box = $("projectDetectBox");
    if (!dir) {
      box.classList.add("hidden");
      return;
    }
    try {
      const res = await api("/api/project/inspect", "POST", { target_dir: dir });
      const p = res.project;
      box.classList.remove("hidden");
      box.classList.toggle("ok", ["maapcr", "m9a_standard", "maafw_flat"].includes(p.kind));
      box.innerHTML = `<strong>${escapeHtml(p.label)}</strong>${
        p.existing_nodes_count
          ? `<br/>已扫描现有 ${p.existing_nodes_count} 个节点，导入时将<strong>自动避让重名冲突</strong>`
          : ""
      }`;
    } catch {
      box.classList.add("hidden");
    }
  }

  $("btnInspectProject").onclick = inspectProjectPath;

  $("expTargetDir").addEventListener("input", () => {
    $("expTargetDir").dataset.userEdited = "1";
  });

  document.querySelectorAll("#exportModes .export-card").forEach((card) => {
    card.addEventListener("click", () => {
      state.exportMode = card.dataset.export;
      delete $("expTargetDir").dataset.userEdited;
      document.querySelectorAll("#exportModes .export-card").forEach((c) => c.classList.toggle("active", c === card));
      syncExportDefaults();
    });
  });

  $("btnDoExport").onclick = async () => {
    if (!state.steps.length) return toast("当前没有可导出的步骤，请先录制一遍");
    try {
      const res = await api("/api/export", "POST", {
        mode: state.exportMode,
        task_name: $("expTaskName").value.trim() || "RecordedTask",
        task_label: $("expTaskLabel").value.trim() || "录制任务",
        task_group: $("expTaskGroup").value,
        target_dir: $("expTargetDir").value.trim(),
        register_interface: $("chkExpRegister").checked,
        include_combo_task: $("chkExpCombo").checked,
        split_files: $("chkExpSplitFiles").checked,
        run_official_verify: $("chkExpVerify").checked,
        project_name: $("expProjectName").value.trim() || "MaaNewGame",
        copy_ocr_models: $("chkExpCopyOcr").checked,
        anti_lag_profile: $("selectAntiLag").value,
      });
      const r = res.result;
      const box = $("exportResult");
      box.classList.remove("hidden");
      const taskNames = (r.tasks || []).map((t) => `${t.label} (${t.name})`).join("、");
      const valOk = (r.validation_errors || []).length === 0;
      box.innerHTML = `
        <strong>✅ 导入 / 导出成功！</strong><br/>
        • 包含任务项（共 ${(r.tasks || []).length} 项）：<code>${escapeHtml(taskNames || r.entry)}</code><br/>
        • 编译节点：共 ${r.stats.nodes} 个（含 ${r.stats.retry_nodes} 个抗卡顿自动复点节点${r.conflict_avoided_from ? `，已避让目标项目 ${r.conflict_avoided_from} 个已有节点` : ""}）<br/>
        • 输出根目录：<code>${escapeHtml(r.output_root)}</code><br/>
        • 流程文件：<code>${escapeHtml(r.task_file || r.pipeline_file)}</code><br/>
        • 素材目录：<code>${escapeHtml(r.image_dir)}</code>（${(r.copied_images || []).length} 张去重模板图）<br/>
        • 合规体检：${valOk ? '<strong style="color:#86efac">通过（0 报错）</strong>' : `<strong style="color:#fca5a5">${escapeHtml(r.validation_errors.join("; "))}</strong>`}
        ${r.interface_registered ? `<br/>• 已安全注册到 <code>interface.json</code>${r.interface_backup ? `（已自动备份）` : ""}` : ""}
        ${r.official_verify ? `<br/>• 官方 verify_pipeline.py 结果：<code>${escapeHtml(r.official_verify)}</code>` : ""}
        ${r.ocr_copied ? `<br/>• 已自动复制 OCR 模型，可直接双击 <code>start_task.bat</code> 运行！` : ""}
        ${r.next_step ? `<br/>• 下一步提示：${escapeHtml(r.next_step)}` : ""}
      `;
      addLog(`导入/导出成功 -> ${r.output_root}`, "ok");
      toast("导入/导出成功！");
    } catch (err) {
      addLog(`导出失败: ${err.message}`, "err");
      toast(err.message);
    }
  };

  // =========================================================================
  // 弹窗：JSON 预览 / 设置 / 历史工程
  // =========================================================================
  async function loadJsonPreview() {
    const fmt = $("jsonFmtSelect").value;
    const prof = $("selectAntiLag").value;
    const data = await api(`/api/pipeline/preview?format=${fmt}&profile=${prof}`);
    $("jsonPreviewCode").textContent = JSON.stringify(data.pipeline, null, 2);
  }
  $("btnPreviewJson").onclick = async () => {
    $("modalJson").classList.remove("hidden");
    await loadJsonPreview();
  };
  $("jsonFmtSelect").onchange = loadJsonPreview;
  $("btnCopyJson").onclick = async () => {
    await navigator.clipboard.writeText($("jsonPreviewCode").textContent);
    toast("已复制 Pipeline JSON");
  };

  $("btnSettings").onclick = () => {
    const c = state.status?.config || {};
    $("cfgMaafwDir").value = c.maafw_dir || "";
    $("cfgOcrDir").value = c.ocr_model_dir || "";
    $("cfgMaapcrDir").value = c.default_maapcr_dir || "";
    $("cfgVlmBase").value = c.vlm_api_base || "";
    $("cfgVlmModel").value = c.vlm_model || "";
    $("cfgVlmKey").value = "";
    $("cfgVlmKey").placeholder = c.has_vlm_key ? `已配置 (${c.vlm_api_key_masked})，留空保持不变` : "sk-...";
    $("modalSettings").classList.remove("hidden");
  };

  const AI_PRESETS = {
    gemini: { base: "https://generativelanguage.googleapis.com/v1beta/openai", model: "gemini-2.5-flash" },
    qwen: { base: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-vl-max" },
    openai: { base: "https://api.openai.com/v1", model: "gpt-4o-mini" },
    ollama: { base: "http://127.0.0.1:11434/v1", model: "qwen2.5vl:7b" },
  };
  document.querySelectorAll("[data-ai-preset]").forEach((btn) => {
    btn.onclick = () => {
      const p = AI_PRESETS[btn.dataset.aiPreset];
      if (p) {
        $("cfgVlmBase").value = p.base;
        $("cfgVlmModel").value = p.model;
      }
    };
  });

  $("btnSaveSettings").onclick = async () => {
    try {
      await api("/api/config", "POST", {
        maafw_dir: $("cfgMaafwDir").value.trim(),
        ocr_model_dir: $("cfgOcrDir").value.trim(),
        default_maapcr_dir: $("cfgMaapcrDir").value.trim(),
        vlm_api_base: $("cfgVlmBase").value.trim(),
        vlm_model: $("cfgVlmModel").value.trim(),
        vlm_api_key: $("cfgVlmKey").value.trim(),
      });
      $("modalSettings").classList.add("hidden");
      await refreshStatus();
      toast("配置已保存");
    } catch (err) {
      toast(err.message);
    }
  };

  $("btnHistory").onclick = () => {
    const list = $("historyList");
    const sessions = state.status?.sessions || [];
    list.innerHTML = "";
    sessions.forEach((s) => {
      const div = document.createElement("div");
      div.className = "history-item";
      div.innerHTML = `
        <div>
          <strong>${escapeHtml(s.task_label || s.task_name)}</strong>
          <div style="font-size:11px;color:#8ea0c2">${escapeHtml(s.session_id)} · ${escapeHtml(s.updated_at || "")}</div>
        </div>
        <button class="btn small">打开</button>
      `;
      div.onclick = async () => {
        await api("/api/session/select", "POST", { session_id: s.session_id });
        $("modalHistory").classList.add("hidden");
        exitInspectMode();
        await refreshStatus();
        toast(`已切换到工程: ${s.task_label || s.task_name}`);
      };
      list.appendChild(div);
    });
    $("modalHistory").classList.remove("hidden");
  };

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.onclick = () => $(btn.dataset.close).classList.add("hidden");
  });
  $("btnClearLog").onclick = () => { $("logBody").innerHTML = ""; };

  // 体检 Doctor 弹窗
  async function openDoctor() {
    $("modalDoctor").classList.remove("hidden");
    $("doctorBody").innerHTML = "正在检测环境...";
    try {
      const rep = await api("/api/doctor");
      $("doctorBody").innerHTML = `
        <div style="font-size:13px;font-weight:700;color:${rep.healthy ? "#86efac" : "#fca5a5"}">
          ${rep.healthy ? "✅ 核心环境全部健康就绪" : "⚠️ 发现异常项，请按下方建议处理"}（通过 ${rep.passed}/${rep.total}）
        </div>
        ${(rep.checks || []).map((c) => `
          <div class="doctor-row">
            <div>
              <strong>${c.ok ? "✅" : "❌"} ${escapeHtml(c.name)}</strong>
              <div style="font-size:11.5px;color:#93a8cc;margin-top:2px">${escapeHtml(c.detail)}</div>
              ${c.fix ? `<div style="font-size:11.5px;color:#fcd34d;margin-top:2px">建议：${escapeHtml(c.fix)}</div>` : ""}
            </div>
          </div>
        `).join("")}
      `;
    } catch (err) {
      $("doctorBody").textContent = err.message;
    }
  }
  $("btnDoctor").onclick = openDoctor;
  $("runtimeChip").onclick = openDoctor;

  // 试跑复盘 Trace 弹窗（借鉴 MaaTrace / MaaLogAnalyzer / MaaEvidenceKit）
  $("btnShowTrace").onclick = async () => {
    $("modalTrace").classList.remove("hidden");
    const body = $("traceBody");
    try {
      const tr = await api("/api/trace");
      state.lastTraceDoc = tr;
      if (tr.empty) {
        body.innerHTML = `<div style="color:#8ea0c2">当前工程尚无试跑复盘记录，请先点击「▶ 一键试跑验证」。</div>`;
        return;
      }
      const sid = encodeURIComponent(state.status?.session?.session_id || "");
      const failImgHtml = tr.failure_screen
        ? `<div><div style="font-size:12px;color:#fca5a5;margin-bottom:4px">失败现场截图证据：</div><img src="/api/session/file/${encodeURIComponent(tr.failure_screen)}?sid=${sid}&t=${Date.now()}" style="max-width:100%;border-radius:8px;border:1px solid #ef4444" /></div>`
        : "";
      const evHtml = (tr.events || [])
        .filter((e) => e.msg === "Node.Recognition.Succeeded" || e.msg === "Node.PipelineNode.Failed")
        .map((e) => {
          const cls = e.msg === "Node.PipelineNode.Failed" ? "fail" : (e.is_retry ? "retry" : "ok");
          const tag = e.msg === "Node.PipelineNode.Failed" ? "✖ 超时失败" : (e.is_retry ? "⚡ 触发复点" : (e.is_jumpback ? "🛡️ 弹窗/调度" : "✔ 识别命中"));
          const sc = e.detail?.score !== undefined ? `分=${e.detail.score}` : "";
          return `<div class="trace-item ${cls}"><span><strong>${tag}</strong> · ${escapeHtml(e.node)} ${sc}</span><span style="color:#8ea0c2">${e.ts}s</span></div>`;
        })
        .join("");
      body.innerHTML = `
        <div class="summary-bar">
          <span>状态: <strong>${escapeHtml(tr.status)}</strong></span>
          <span>耗时: <strong>${tr.elapsed_sec}s</strong></span>
          <span>卡顿复点: <strong>${tr.retry_count}</strong> 次</span>
          <span>弹窗拦截: <strong>${tr.guard_hits || 0}</strong> 次</span>
          <span>入口: <code>${escapeHtml(tr.entry)}</code></span>
        </div>
        ${tr.error ? `<div style="color:#fca5a5;font-size:12px">原因：${escapeHtml(tr.error)}</div>` : ""}
        ${failImgHtml}
        <div style="display:flex;flex-direction:column;gap:5px;max-height:46vh;overflow-y:auto">${evHtml || "<div style='color:#8ea0c2'>无识别事件</div>"}</div>
      `;
    } catch (err) {
      body.textContent = err.message;
    }
  };
  $("btnCopyTrace").onclick = async () => {
    if (!state.lastTraceDoc) return;
    await navigator.clipboard.writeText(JSON.stringify(state.lastTraceDoc, null, 2));
    toast("已复制结构化诊断证据 JSON，可直接发给 AI 排障！");
  };

  // =========================================================================
  // SSE 实时事件流
  // =========================================================================
  function connectSSE() {
    const es = new EventSource("/api/events");
    es.addEventListener("raw_event_recorded", (e) => {
      const d = JSON.parse(e.data);
      $("recCount").textContent = String(d.index);
      addLog(`已录制第 ${d.index} 步: ${d.action_type} (${d.x}, ${d.y}) [${d.source}]`);
    });
    es.addEventListener("verify_event", (e) => {
      const d = JSON.parse(e.data);
      if (d.msg === "Node.Recognition.Succeeded") {
        const isRetry = String(d.node).endsWith("_Retry");
        if (d.step_id) state.stepRunState[d.step_id] = isRetry ? "retrying" : "running";
        const sc = d.detail?.score ? ` (分=${d.detail.score})` : "";
        addLog(
          isRetry
            ? `⚡ 检测到界面未跳转，已触发自动复点: ${d.node}${sc}`
            : `✔ 识别命中: ${d.node}${sc}`,
          isRetry ? "warn" : "ok"
        );
        renderSteps();
      } else if (d.msg === "Node.PipelineNode.Failed") {
        if (d.step_id) state.stepRunState[d.step_id] = "failed";
        addLog(`✖ 节点超时失败: ${d.node}`, "err");
        renderSteps();
      }
    });
    es.addEventListener("verify_done", (e) => {
      const d = JSON.parse(e.data);
      state.verifying = false;
      updateControlsUI();
      if (d.status === "succeeded") {
        addLog(`🎉 试跑全部通过！耗时 ${d.elapsed_sec}s（触发卡顿自动复点 ${d.retry_count} 次）`, "ok");
        toast(`试跑全部通过！（自动复点 ${d.retry_count} 次）`, 3500);
      } else if (d.status === "cancelled") {
        addLog("试跑已手动停止", "warn");
      } else {
        addLog(`试跑暂停：${d.error || d.failed_node}`, "err");
      }
    });
    es.addEventListener("takeover_required", (e) => {
      const d = JSON.parse(e.data);
      state.takeoverMode = true;
      updateControlsUI();
      addLog(`⚠️ ${d.message}`, "warn");
    });
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // 启动加载
  connectSSE();
  refreshStatus().then(() => {
    scanAdb();
  });
})();
