<script setup>
import { ref, onMounted, onUnmounted } from 'vue';
import { useHashRoute } from '@/router.js';
import { SubtitleOverlay } from '@/components/SubtitleOverlay';
import { MuteAssistPanel } from '@/components/MuteAssistPanel';
import { SummaryPanel } from '@/components/SummaryPanel';
import { AudioDevicePanel } from '@/components/AudioDevicePanel';
import { AsrSettingsPanel } from '@/components/AsrSettingsPanel';
import { SummarySettingsPanel } from '@/components/SummarySettingsPanel';
import { HistoryPanel } from '@/components/HistoryPanel';
import { HelpDialog } from '@/components/HelpDialog';
import { TranscriptionPanel } from '@/components/TranscriptionPanel';
import { RecordingControl } from '@/components/RecordingControl';
import { LoadProgressBar } from '@/components/LoadProgressBar';
import { muteAssistStore } from '@/stores/mute-assist-store.js';
import { summaryStore } from '@/stores/summary-store.js';
import { workspaceStore } from '@/stores/workspace-store.js';
import { subtitleStore } from '@/stores/subtitle-store.js';
import { helpStore } from '@/stores/help-store.js';
import { sceneStore } from '@/stores/scene-store.js';
import { expressionSettingsStore } from '@/stores/expression-settings-store.js';
import { asrSettingsStore } from '@/stores/asr-settings-store.js';
import { summaryTemplateStore } from '@/stores/summary-template-store.js';
import { llmProviderStore } from '@/stores/llm-provider-store.js';
import { notificationStore } from '@/stores/notification-store.js';
import { useMeetingHistory } from '@/composables/useMeetingHistory.js';
import { useIPCListeners } from '@/composables/useIPCListeners.js';
import { useOfflineTranscript } from '@/composables/useOfflineTranscript.js';
import { useModelStatus } from '@/composables/useModelStatus.js';
import { useEnvStatus } from '@/composables/useEnvStatus.js';
import { useLoadProgress } from '@/composables/useLoadProgress.js';

const { currentRoute } = useHashRoute();

const status = ref('disconnected');
const transcriptions = ref([]);

// ── 音频源独立开关 ──
const systemAudioEnabled = ref(true);
const micEnabled = ref(true);

// ── 会议控制 ──
const meetingActive = ref(false);
const meetingStopping = ref(false);
const lastMeetingInfo = ref(null);

// ── 错误通知（统一走全局 notificationStore，使任意模块都能推送错误）──
function showError(msg) {
  notificationStore.notifyError(msg);
}
function dismissError() {
  notificationStore.dismiss();
}

// ── 会议历史 ──
const historyVisible = ref(false);
const devicePanelVisible = ref(false);
const asrPanelVisible = ref(false);
const summarySettingsVisible = ref(false);
const historyPanelRef = ref(null);
const loadedMeetingId = ref(null);

const { checkUnsavedSummary, toggleHistory, loadMeeting, deleteMeeting, backToLive } = useMeetingHistory({
  transcriptions, historyVisible, historyPanelRef, loadedMeetingId,
});

// ── 录音重解析字幕（回看模式） ──
const offlineTranscript = useOfflineTranscript({ transcriptions, loadedMeetingId });

// 载入历史会议后，探测/准备离线字幕轨道
async function onLoadMeeting(meetingId) {
  await loadMeeting(meetingId);
  if (loadedMeetingId.value) {
    await offlineTranscript.onMeetingLoaded(loadedMeetingId.value);
  }
}

async function onBackToLive() {
  await backToLive();
  offlineTranscript.reset();
}

/**
 * 根据当前音频开关计算 source_type 参数。
 */
function getSourceType() {
  if (systemAudioEnabled.value && micEnabled.value) return 'both';
  if (systemAudioEnabled.value) return 'wasapi';
  if (micEnabled.value) return 'mic';
  return 'wasapi'; // 至少保留一个
}

/**
 * 启动时自动加载上次有内容的会议记录到 UI。
 */
async function autoLoadLastMeeting() {
  if (!window.electronAPI) return;
  try {
    const result = await window.electronAPI.listMeetings();
    if (!result.ok || !result.meetings?.length) return;
    const last = result.meetings[0];
    if (last.transcription_count <= 0) return;

    const loadResult = await window.electronAPI.loadMeeting(last.meeting_id);
    if (!loadResult.ok) return;

    const { transcriptions: trans, summaries } = loadResult.data;
    transcriptions.value = (trans || []).map((t, i) => ({
      id: i + 1,
      text: t.text,
      language: t.language || '',
      speaker: t.speaker || '',
      source: t.source || '',
      timestamp: t.timestamp
        ? new Date(t.timestamp * 1000).toLocaleTimeString()
        : '',
      epoch: t.timestamp ? t.timestamp * 1000 : null,
      segmentStart: typeof t.segment_start === 'number' ? t.segment_start : null,
      segmentEnd: typeof t.segment_end === 'number' ? t.segment_end : null,
      annotations: [],
    }));

    summaryStore.clearAll();
    if (summaries?.segments) {
      for (const seg of summaries.segments) {
        summaryStore.addSegmentSummary(seg);
      }
    }
    if (summaries?.global_summary) {
      summaryStore.updateGlobalSummary({
        ...summaries.global_summary,
        action_items: summaries.action_items || [],
      });
    }
    summaryStore.markSaved();
    lastMeetingInfo.value = last;
  } catch (err) {
    console.error('[App] Failed to auto-load last meeting:', err);
  }
}

/**
 * 开始会议 — 如果已加载上次数据走继续/新建分支，否则直接新建。
 */
function startMeeting() {
  if (!window.electronAPI || meetingActive.value) return;
  if (!systemAudioEnabled.value && !micEnabled.value) {
    showError('请至少启用一个音频源（系统音频或麦克风）');
    return;
  }
  doStartNewMeeting();
}

/**
 * 开始全新会议 — 清空上次数据并启动。
 */
async function doStartNewMeeting() {
  if (!systemAudioEnabled.value && !micEnabled.value) {
    showError('请至少启用一个音频源（系统音频或麦克风）');
    return;
  }
  lastMeetingInfo.value = null;
  transcriptions.value = [];
  summaryStore.clearAll();
  workspaceStore.reset();
  loadedMeetingId.value = null;
  offlineTranscript.reset();

  const source = getSourceType();
  await window.electronAPI.sendControl('switch_source', { source });
}

/**
 * 继续上次会议 — 数据已在 UI 中，直接传递 meeting_id 给后端启动。
 */
async function doContinueMeeting() {
  const mid = lastMeetingInfo.value?.meeting_id;
  lastMeetingInfo.value = null;

  if (!mid || !window.electronAPI) {
    doStartNewMeeting();
    return;
  }
  if (!systemAudioEnabled.value && !micEnabled.value) {
    showError('请至少启用一个音频源（系统音频或麦克风）');
    return;
  }
  loadedMeetingId.value = null;
  const source = getSourceType();
  await window.electronAPI.sendControl('switch_source', { source, meeting_id: mid });
}

/**
 * 停止会议 — 停止采集。
 */
async function stopMeeting() {
  if (!window.electronAPI || !meetingActive.value || meetingStopping.value) return;
  meetingStopping.value = true;
  await window.electronAPI.sendControl('stop');
}

/**
 * 音频源开关变化时，如果会议正在进行，重新配置。
 */
async function onAudioToggle() {
  if (!meetingActive.value) {
    syncAudioStateToMenu();
    return;
  }
  if (!systemAudioEnabled.value && !micEnabled.value) {
    showError('至少需要一个音频源，已自动恢复系统音频');
    systemAudioEnabled.value = true;
    syncAudioStateToMenu();
    return;
  }
  const source = getSourceType();
  await window.electronAPI.sendControl('switch_source', { source });
  syncAudioStateToMenu();
}

// ── 菜单栏 ↔ 工具栏同步 ──

function syncAudioStateToMenu() {
  window.electronAPI?.syncAudioState?.({
    systemAudio: systemAudioEnabled.value,
    mic: micEnabled.value,
  });
}

function handleMenuAction(action, data) {
  switch (action) {
    case 'start-meeting':
      startMeeting();
      break;
    case 'stop-meeting':
      stopMeeting();
      break;
    case 'toggle-history':
      toggleHistory();
      break;
    case 'enable-system-audio':
      systemAudioEnabled.value = true;
      onAudioToggle();
      syncAudioStateToMenu();
      break;
    case 'disable-system-audio':
      systemAudioEnabled.value = false;
      onAudioToggle();
      syncAudioStateToMenu();
      break;
    case 'enable-mic':
      micEnabled.value = true;
      onAudioToggle();
      syncAudioStateToMenu();
      break;
    case 'disable-mic':
      micEnabled.value = false;
      onAudioToggle();
      syncAudioStateToMenu();
      break;
    case 'open-overlay':
      openOverlay();
      break;
    case 'toggle-mute-assist':
      muteAssistStore.toggleVisible();
      break;
    case 'toggle-summary':
      summaryStore.toggleVisible();
      break;
    case 'clear-transcriptions':
      clearTranscriptions();
      break;
    case 'device-testing':
      status.value = `测试 ${data?.type === 'loopback' ? '系统音频' : '麦克风'} 设备…`;
      break;
    case 'device-test-result':
      status.value = meetingActive.value ? 'running' : 'ready';
      break;
    case 'device-changed':
      // 设备已在 main.js 侧更新，仅做 UI 反馈
      break;
    case 'toggle-device-panel':
      devicePanelVisible.value = !devicePanelVisible.value;
      break;
    case 'toggle-summary-settings':
      summarySettingsVisible.value = !summarySettingsVisible.value;
      break;
    case 'save-workspace':
      saveWorkspace();
      break;
    case 'help-about':
      helpStore.open('about');
      break;
    case 'help-shortcuts':
      helpStore.open('shortcuts');
      break;
    case 'help-doc':
      helpStore.open('doc');
      break;
  }
}

const ipcListeners = useIPCListeners({
  status, meetingActive, meetingStopping, lastMeetingInfo, transcriptions,
  showError, handleMenuAction, syncAudioStateToMenu,
});

let offlineUnbind = null;

// ── 语音模型下载状态（打包发行版模型缺失时提示） ──
const modelStatus = useModelStatus();
let modelUnbind = null;

// ── 轻量版运行环境状态（依赖缺失时引导安装） ──
const envStatus = useEnvStatus();
let envUnbind = null;

// ── 模型加载 / 会议启动进度（显示当前步骤与耗时） ──
const loadProgress = useLoadProgress();
let loadProgressUnbind = null;

onMounted(async () => {
  if (currentRoute.value !== 'main') return;
  window.addEventListener('beforeunload', onBeforeUnload);
  await ipcListeners.setup();
  offlineUnbind = offlineTranscript.bind();
  modelUnbind = modelStatus.bind();
  envUnbind = envStatus.bind();
  loadProgressUnbind = loadProgress.bind();
  await autoLoadLastMeeting();
  sceneStore.load();
  expressionSettingsStore.load();
  asrSettingsStore.load();
  summaryTemplateStore.load();
  llmProviderStore.load();
  modelStatus.check();
  envStatus.check();
});

onUnmounted(() => {
  ipcListeners.cleanup();
  offlineUnbind?.();
  modelUnbind?.();
  envUnbind?.();
  loadProgressUnbind?.();
  window.removeEventListener('beforeunload', onBeforeUnload);
});

function onBeforeUnload(e) {
  if (workspaceStore.isDirty.value && summaryStore.activeMeetingId.value) {
    e.preventDefault();
    e.returnValue = '';
  }
}

// ── 全局保存 ──

const saving = ref(false);

async function saveWorkspace() {
  const meetingId = summaryStore.activeMeetingId.value;
  if (!meetingId || !workspaceStore.isDirty.value) return;
  saving.value = true;
  try {
    if (summaryStore.isDirty.value && summaryStore.hasSummaryContent.value && window.electronAPI?.saveMeetingSummaries) {
      const data = summaryStore.getSummariesForSave();
      const result = await window.electronAPI.saveMeetingSummaries(meetingId, data);
      if (!result.ok) {
        showError('保存失败：' + (result.error || '未知错误'));
        return;
      }
    }
    if (workspaceStore.state.transcriptionEdited && window.electronAPI?.saveTranscriptions) {
      const txData = subtitleStore.getTranscriptionsForSave();
      const result = await window.electronAPI.saveTranscriptions(meetingId, txData);
      if (!result.ok) {
        showError('字幕保存失败：' + (result.error || '未知错误'));
        return;
      }
    }
    workspaceStore.markAllSaved();
  } catch (err) {
    showError('保存失败：' + err.message);
  } finally {
    saving.value = false;
  }
}

function openOverlay() {
  if (window.electronAPI) {
    window.electronAPI.openOverlay();
  }
}

function clearTranscriptions() {
  transcriptions.value = [];
}

</script>

<template>
  <!-- 悬浮窗视图 -->
  <SubtitleOverlay v-if="currentRoute === 'overlay'" />

  <!-- 主窗口视图 -->
  <div v-else class="app">
    <header class="header">
      <h1 class="title">Imok</h1>
      <div class="header-actions">
        <!-- 会议开始/停止按钮 -->
        <template v-if="!meetingActive && lastMeetingInfo">
          <button
            class="btn-meeting btn-start"
            @click="doContinueMeeting"
            :disabled="status === 'loading'"
            title="继续上次会议"
          >
            ▶ 继续会议
          </button>
          <button
            class="btn-meeting btn-new"
            @click="doStartNewMeeting"
            :disabled="status === 'loading'"
            title="开始新会议"
          >
            ✦ 新会议
          </button>
        </template>
        <button
          v-else-if="!meetingActive"
          class="btn-meeting btn-start"
          @click="startMeeting"
          :disabled="status === 'loading'"
          title="开始会议录制"
        >
          ▶ 开始会议
        </button>
        <button
          v-else
          class="btn-meeting btn-stop"
          @click="stopMeeting"
          :disabled="meetingStopping"
          title="停止会议录制"
        >
          {{ meetingStopping ? '⏳ 停止中…' : '⏹ 停止' }}
        </button>

        <!-- 音频源独立开关 -->
        <label class="audio-toggle" :class="{ active: systemAudioEnabled }" title="系统音频（Teams/Zoom 等）">
          <input type="checkbox" v-model="systemAudioEnabled" @change="onAudioToggle" />
          🔊
        </label>
        <label class="audio-toggle" :class="{ active: micEnabled }" title="麦克风">
          <input type="checkbox" v-model="micEnabled" @change="onAudioToggle" />
          🎤
        </label>

        <button
          class="btn-icon"
          :class="{ active: devicePanelVisible }"
          @click="devicePanelVisible = !devicePanelVisible"
          title="音频设备监控"
        >🎛</button>

        <button
          class="btn-icon"
          :class="{ active: asrPanelVisible }"
          @click="asrPanelVisible = !asrPanelVisible"
          title="语音识别设置（速度/精度）"
        >🎚</button>

        <button
          class="btn-icon"
          :class="{ active: summarySettingsVisible }"
          @click="summarySettingsVisible = !summarySettingsVisible"
          title="会议总结设置（模板 / 语言模型）"
        >⚙️</button>

        <span class="header-sep"></span>

        <!-- 全局保存 -->
        <button
          class="btn-save"
          :class="{ dirty: workspaceStore.isDirty.value }"
          :disabled="!workspaceStore.canSave.value || saving"
          @click="saveWorkspace"
          :title="workspaceStore.isDirty.value ? '保存工作区 (Ctrl+S)' : '无需保存'"
        >
          {{ saving ? '⏳' : '💾' }}
        </button>

        <!-- 功能按钮 -->
        <button class="btn-icon" @click="openOverlay" title="打开悬浮字幕">🎯</button>
        <button class="btn-icon" @click="muteAssistStore.toggleVisible()" title="闭麦表达助手 (Ctrl+Shift+M)">💬</button>
        <button class="btn-icon" @click="summaryStore.toggleVisible()" title="会议摘要面板">📝</button>
        <button
          class="btn-icon"
          :class="{ active: historyVisible }"
          @click="toggleHistory"
          title="查看历史会议记录"
        >📂</button>

        <span class="header-sep"></span>
        <RecordingControl :meeting-active="meetingActive" />

        <span class="status-badge" :class="status">{{ status }}</span>
      </div>
    </header>

    <!-- 错误通知条 -->
    <div v-if="notificationStore.state.errorMessage" class="error-bar">
      <span>⚠ {{ notificationStore.state.errorMessage }}</span>
      <button class="error-dismiss" @click="dismissError">✕</button>
    </div>

    <!-- 模型加载 / 会议启动进度 -->
    <LoadProgressBar :progress="loadProgress" />

    <!-- 轻量版依赖环境未就绪提示条 -->
    <div v-if="envStatus.state.checked && !envStatus.state.ready" class="env-bar">
      <template v-if="envStatus.state.installing">
        <span class="env-bar-msg">⏳ 正在安装运行依赖（首次较慢，需联网下载数 GB，请耐心等待）…</span>
        <code v-if="envStatus.state.logLines.length" class="env-bar-log">{{ envStatus.state.logLines[envStatus.state.logLines.length - 1] }}</code>
      </template>
      <template v-else>
        <span class="env-bar-msg">
          ⚙ 运行依赖尚未安装{{ envStatus.state.missing ? '（缺少 ' + envStatus.state.missing + '）' : '' }}，需安装后才能进行录音与转写。
        </span>
        <span v-if="envStatus.state.error" class="env-bar-err">{{ envStatus.state.error }}</span>
        <button class="btn-install-env" @click="envStatus.install()">一键安装依赖</button>
      </template>
    </div>

    <!-- 语音模型未下载提示条 -->
    <div v-if="modelStatus.state.checked && !modelStatus.state.present" class="model-bar">
      <span v-if="modelStatus.state.downloading">
        ⏳ {{ modelStatus.state.message || '正在下载语音模型…' }}（首次下载较大，请保持网络连接）
      </span>
      <template v-else>
        <span>🎙 语音识别模型{{ modelStatus.state.modelSize ? '（' + modelStatus.state.modelSize + '）' : '' }}尚未下载，需下载后才能进行语音转写。</span>
        <button class="btn-download-model" @click="modelStatus.download()">下载模型</button>
      </template>
    </div>

    <!-- 回看提示条 -->
    <div v-if="loadedMeetingId" class="review-bar">
      <span>📖 正在回看历史会议: {{ loadedMeetingId }}</span>

      <!-- 字幕轨道切换：原字幕 / 录音解析字幕 -->
      <div v-if="offlineTranscript.hasOffline.value" class="track-switch">
        <button
          class="track-btn"
          :class="{ active: offlineTranscript.activeTrack.value === 'original' }"
          @click="offlineTranscript.switchTrack('original')"
        >原字幕</button>
        <button
          class="track-btn"
          :class="{ active: offlineTranscript.activeTrack.value === 'offline' }"
          @click="offlineTranscript.switchTrack('offline')"
        >🎙 录音解析</button>
      </div>

      <!-- 解析进度 -->
      <span v-if="offlineTranscript.progress.running" class="retranscribe-progress">
        解析录音中 {{ Math.round(offlineTranscript.progress.ratio * 100) }}%
      </span>
      <button
        v-else
        class="btn-retranscribe"
        @click="offlineTranscript.startRetranscribe()"
        :title="offlineTranscript.hasOffline.value ? '重新解析录音，覆盖已有解析字幕' : '对录音重新解析，生成独立字幕（偏准确性，耗时较长）'"
      >{{ offlineTranscript.hasOffline.value ? '↻ 重新解析录音' : '🎙 解析录音生成字幕' }}</button>

      <button class="btn-back-live" @click="onBackToLive">返回实时</button>
    </div>

    <!-- 历史会议面板 -->
    <HistoryPanel
      ref="historyPanelRef"
      :visible="historyVisible"
      :loaded-meeting-id="loadedMeetingId"
      @close="historyVisible = false"
      @load="onLoadMeeting"
      @delete="deleteMeeting"
    />

    <!-- 音频设备监控面板 -->
    <AudioDevicePanel
      :visible="devicePanelVisible"
      @close="devicePanelVisible = false"
    />

    <!-- 语音识别设置面板 -->
    <AsrSettingsPanel
      :visible="asrPanelVisible"
      @close="asrPanelVisible = false"
    />

    <!-- 会议总结设置（模板 / 语言模型） -->
    <SummarySettingsPanel
      :visible="summarySettingsVisible"
      @close="summarySettingsVisible = false"
    />

    <main class="content">
      <!-- 会议摘要面板 -->
      <SummaryPanel />

      <!-- 闭麦表达助手 -->
      <MuteAssistPanel />

      <TranscriptionPanel
        :transcriptions="transcriptions"
        :meeting-active="meetingActive"
        @clear="clearTranscriptions"
      />
    </main>

    <HelpDialog />
  </div>
</template>

<style scoped src="./App.scoped.css"></style>
