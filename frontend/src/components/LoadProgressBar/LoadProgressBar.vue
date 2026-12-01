<script setup>
/**
 * 加载进度条 — 显示后端正在做什么（加载模型 / 打开设备 …）及每一步耗时。
 *
 * - 开始会议：醒目展示，进行中默认展开步骤明细，完成后折叠并自动隐藏
 * - 后台预热：单行低调展示，可展开明细；开始会议进行时让位给开始进度
 */
import { ref, watch, computed } from 'vue';
import { formatMs } from '@/composables/useLoadProgress.js';

const props = defineProps({
  /** useLoadProgress() 的返回值 */
  progress: { type: Object, required: true },
});

const start = props.progress.phases.start;
const warmup = props.progress.phases.warmup;

const startExpanded = ref(true);
const warmupExpanded = ref(false);

// 开始会议时展开明细；完成后自动折叠（失败保持展开）
watch(() => start.active, (active) => {
  if (active) startExpanded.value = true;
  else if (!start.failed) startExpanded.value = false;
});

const showStart = computed(() => start.visible);
const showWarmup = computed(() => warmup.visible && !start.visible);

const STATE_ICON = {
  running: '⟳',
  background: '⟳',
  done: '✓',
  cached: '✓',
  skipped: '–',
  error: '✗',
};

function stateText(s) {
  const ms = props.progress.stepMs(s);
  switch (s.state) {
    case 'cached': return '已缓存';
    case 'skipped': return s.detail || '已跳过';
    case 'background': return `后台 ${formatMs(ms)}`;
    default: return formatMs(ms);
  }
}

function headIcon(p) {
  if (p.active) return '⏳';
  return p.failed ? '⚠' : '✓';
}

function headText(p, activeTitle) {
  const running = props.progress.runningStep(p === start ? 'start' : 'warmup');
  if (p.active) return running ? `${activeTitle}：${running.label}…` : `${activeTitle}…`;
  return p.title;
}
</script>

<template>
  <!-- 开始会议进度 -->
  <div v-if="showStart" class="lp-bar lp-start" :class="{ failed: start.failed, done: !start.active && !start.failed }">
    <div class="lp-head">
      <span class="lp-icon">{{ headIcon(start) }}</span>
      <span class="lp-title">{{ headText(start, '正在启动会议') }}</span>
      <span v-if="start.detail" class="lp-sub">（{{ start.detail }}）</span>
      <span class="lp-total">{{ start.active ? '已用' : '共' }} {{ formatMs(progress.phaseMs('start')) }}</span>
      <span v-if="start.failed && start.error" class="lp-err">{{ start.error }}</span>
      <button class="lp-btn" @click="startExpanded = !startExpanded">
        {{ startExpanded ? '收起' : '详情' }}
      </button>
      <button v-if="!start.active" class="lp-btn lp-close" title="关闭" @click="progress.dismiss('start')">✕</button>
    </div>
    <ul v-if="startExpanded && start.steps.length" class="lp-steps">
      <li v-for="s in start.steps" :key="s.step" :class="'st-' + s.state">
        <span class="lp-step-icon" :class="{ spin: s.state === 'running' || s.state === 'background' }">{{ STATE_ICON[s.state] || '·' }}</span>
        <span class="lp-step-label">{{ s.label }}</span>
        <span v-if="s.detail && s.state !== 'skipped'" class="lp-step-detail">{{ s.detail }}</span>
        <span class="lp-step-ms">{{ stateText(s) }}</span>
      </li>
    </ul>
  </div>

  <!-- 后台预热进度（低调） -->
  <div v-else-if="showWarmup" class="lp-bar lp-warmup" :class="{ done: !warmup.active }">
    <div class="lp-head">
      <span class="lp-icon">{{ headIcon(warmup) }}</span>
      <span class="lp-title">{{ headText(warmup, '后台预加载语音模型') }}</span>
      <span class="lp-total">{{ warmup.active ? '已用' : '用时' }} {{ formatMs(progress.phaseMs('warmup')) }}</span>
      <span v-if="warmup.active" class="lp-hint">可直接开始会议，会自动等待加载完成</span>
      <button class="lp-btn" @click="warmupExpanded = !warmupExpanded">
        {{ warmupExpanded ? '收起' : '详情' }}
      </button>
      <button v-if="!warmup.active" class="lp-btn lp-close" title="关闭" @click="progress.dismiss('warmup')">✕</button>
    </div>
    <ul v-if="warmupExpanded && warmup.steps.length" class="lp-steps">
      <li v-for="s in warmup.steps" :key="s.step" :class="'st-' + s.state">
        <span class="lp-step-icon" :class="{ spin: s.state === 'running' }">{{ STATE_ICON[s.state] || '·' }}</span>
        <span class="lp-step-label">{{ s.label }}</span>
        <span v-if="s.detail && s.state !== 'skipped'" class="lp-step-detail">{{ s.detail }}</span>
        <span class="lp-step-ms">{{ stateText(s) }}</span>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.lp-bar {
  padding: 6px 12px;
  font-size: 13px;
  border-bottom: 1px solid;
}

.lp-start {
  background: #fff8e1;
  border-color: #ffd54f;
  color: #795548;
}
.lp-start.done {
  background: #e8f5e9;
  border-color: #a5d6a7;
  color: #2e7d32;
}
.lp-start.failed {
  background: #ffebee;
  border-color: #ef9a9a;
  color: #c62828;
}

.lp-warmup {
  background: #f5f7fa;
  border-color: #e0e4ea;
  color: #607d8b;
  font-size: 12px;
}
.lp-warmup.done {
  color: #2e7d32;
}

.lp-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.lp-title {
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.lp-sub,
.lp-hint {
  opacity: 0.75;
  white-space: nowrap;
}

.lp-total {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.lp-err {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.lp-btn {
  margin-left: auto;
  font-size: 12px;
  padding: 1px 8px;
  border: 1px solid currentColor;
  border-radius: 4px;
  background: transparent;
  color: inherit;
  cursor: pointer;
  opacity: 0.8;
  white-space: nowrap;
}
.lp-btn:hover { opacity: 1; }
.lp-btn + .lp-btn { margin-left: 0; }

.lp-close {
  border: none;
  padding: 1px 4px;
}

.lp-steps {
  list-style: none;
  margin: 6px 0 2px 22px;
  padding: 0;
  display: grid;
  gap: 2px;
}

.lp-steps li {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}

.lp-step-icon {
  width: 14px;
  text-align: center;
}

.lp-step-detail {
  opacity: 0.6;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.lp-step-ms {
  margin-left: auto;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.st-cached,
.st-skipped { opacity: 0.6; }
.st-error { color: #c62828; }

.spin {
  display: inline-block;
  animation: lp-spin 1s linear infinite;
}

@keyframes lp-spin {
  to { transform: rotate(360deg); }
}
</style>
