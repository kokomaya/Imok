/**
 * 模型加载 / 会议启动进度 — 展示后端当前正在做什么，以及每一步的耗时。
 *
 * 单一职责：订阅后端 load_progress 消息，维护两个阶段的步骤列表：
 *   - warmup：后端就绪后在后台预加载模型（不打扰用户，低调展示）
 *   - start ：点击「开始会议」后的各步骤（醒目展示）
 *
 * 消息格式（backend/ipc/messages.py → IPCMessage.load_progress）：
 *   { phase, step, label, state, elapsed_ms, detail, total_ms }
 *   state: running | done | cached | error | skipped | background
 *   step === 'begin' 表示阶段开始（重置列表）；step === 'all' 表示阶段结束。
 */

import { reactive, ref } from 'vue';

const HIDE_AFTER_MS = { start: 8000, warmup: 5000 };

function createPhase() {
  return reactive({
    active: false,      // 阶段进行中
    visible: false,     // 是否展示（结束后延迟隐藏）
    title: '',
    detail: '',
    startedAt: 0,
    totalMs: 0,
    failed: false,
    error: '',
    steps: [],          // [{ step, label, state, elapsedMs, detail, startedAt }]
  });
}

export function useLoadProgress() {
  const phases = { start: createPhase(), warmup: createPhase() };
  // 每 100ms 刷新一次，用于展示进行中步骤的实时耗时
  const now = ref(Date.now());
  let ticker = null;
  const hideTimers = {};

  function ensureTicker() {
    const anyRunning = Object.values(phases).some(
      (p) => p.active || p.steps.some((s) => s.state === 'running' || s.state === 'background'),
    );
    if (anyRunning && !ticker) {
      ticker = setInterval(() => { now.value = Date.now(); }, 100);
    } else if (!anyRunning && ticker) {
      clearInterval(ticker);
      ticker = null;
    }
  }

  function upsertStep(p, d) {
    let s = p.steps.find((x) => x.step === d.step);
    if (!s) {
      s = reactive({ step: d.step, label: d.label, state: d.state, elapsedMs: 0, detail: '', startedAt: Date.now() });
      p.steps.push(s);
    }
    if (d.state === 'running' && s.state !== 'running') s.startedAt = Date.now();
    s.label = d.label || s.label;
    s.state = d.state;
    s.elapsedMs = d.elapsed_ms || 0;
    if (d.detail) s.detail = d.detail;
  }

  function onProgress(d) {
    const p = phases[d?.phase];
    if (!p) return;
    clearTimeout(hideTimers[d.phase]);

    if (d.step === 'begin') {
      p.active = true;
      p.visible = true;
      p.failed = false;
      p.error = '';
      p.title = d.label;
      p.detail = d.detail || '';
      p.startedAt = Date.now();
      p.totalMs = 0;
      p.steps.splice(0);
    } else if (d.step === 'all') {
      p.active = false;
      p.visible = true;
      p.title = d.label;
      p.totalMs = d.total_ms || d.elapsed_ms || 0;
      p.failed = d.state === 'error';
      p.error = d.detail || '';
      // 失败时不自动隐藏；后台步骤仍在进行时，等它结束再隐藏
      if (!p.failed) scheduleHide(d.phase);
    } else {
      upsertStep(p, d);
      // 阶段已结束后，后台步骤（说话人模型）完成 → 重新计时隐藏
      if (!p.active && !p.failed) scheduleHide(d.phase);
    }
    ensureTicker();
  }

  function scheduleHide(phase) {
    const p = phases[phase];
    clearTimeout(hideTimers[phase]);
    if (p.steps.some((s) => s.state === 'background' || s.state === 'running')) return;
    hideTimers[phase] = setTimeout(() => { p.visible = false; }, HIDE_AFTER_MS[phase]);
  }

  function dismiss(phase) {
    clearTimeout(hideTimers[phase]);
    phases[phase].visible = false;
  }

  /** 步骤耗时（进行中时实时计算）。 */
  function stepMs(s) {
    if (s.state === 'running' || s.state === 'background') return now.value - s.startedAt;
    return s.elapsedMs;
  }

  /** 阶段耗时（进行中时实时计算）。 */
  function phaseMs(phase) {
    const p = phases[phase];
    return p.active ? now.value - p.startedAt : p.totalMs;
  }

  /** 当前正在执行的步骤（用于单行摘要）。 */
  function runningStep(phase) {
    return phases[phase].steps.find((s) => s.state === 'running') || null;
  }

  function bind() {
    if (!window.electronAPI?.on) return () => {};
    const off = window.electronAPI.on('python:load-progress', onProgress);
    return () => {
      off?.();
      if (ticker) clearInterval(ticker);
      ticker = null;
      Object.values(hideTimers).forEach(clearTimeout);
    };
  }

  return { phases, stepMs, phaseMs, runningStep, dismiss, bind };
}

/** 毫秒 → 可读字符串：850ms / 3.2s / 1m05s */
export function formatMs(ms) {
  if (!ms || ms < 0) return '0ms';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  const m = Math.floor(ms / 60000);
  const s = Math.round((ms % 60000) / 1000);
  return `${m}m${String(s).padStart(2, '0')}s`;
}
