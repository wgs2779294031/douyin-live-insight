<script setup>
import { computed } from 'vue'

const props = defineProps({ scope: String, view: Object })
const globalUsage = computed(() => props.scope === 'global')
const line = computed(() => globalUsage.value ? 'usage-line' : 'task-details')
const warning = computed(() => globalUsage.value ? 'provider-result warning' : 'task-notice')
</script>

<template>
  <div :class="globalUsage ? 'usage-state' : 'task-state'" :data-testid="scope + '-usage-coverage'">{{ view.coverage }}</div>
  <div :class="line">{{ globalUsage ? '业务' : '' }}指标记录 {{ view.records }} · SDK 尝试 {{ view.attempts }} · 未发送记录 {{ view.notSent }} · 失败记录 {{ view.failed }}</div>
  <div :class="line">已知输入 {{ view.input }} token · 已知输出 {{ view.output }} token{{ globalUsage ? ' · usage 已知记录 ' + view.knownRecords : '' }}</div>
  <div v-for="gap in view.gaps" :key="gap" :class="warning">{{ gap }}</div>
  <div v-if="globalUsage" class="usage-line">探测记录 {{ view.probeRecords }} · 连接测试记录 {{ view.testRecords }}；{{ view.diagnosticsExcluded ? '独立标记，不计上述业务用量、估算及原业务护栏' : '诊断纳入口径待确认' }}。</div>
  <p v-else class="task-help">探测记录 {{ view.probeRecords }} · 连接测试记录 {{ view.testRecords }}；{{ view.diagnosticsExcluded ? '独立标记，不计上述业务用量与估算' : '诊断纳入口径待确认' }}。未落盘消费者不在统计内。</p>
  <component v-if="!view.estimates.length" :is="globalUsage ? 'div' : 'p'" :class="warning" :data-testid="scope + '-estimate-missing'">没有可用估价依据，不代表费用为零；可能缺少已知 usage 或发送时价格快照。</component>
  <div v-for="estimate in view.estimates" :key="estimate.currency" class="estimate-row" :data-testid="scope + '-estimate'">
    <b>{{ estimate.partial ? '已知部分估算' : '已记录部分估算' }}：{{ estimate.currency }} {{ estimate.amount }}</b>
    <div>已定价分量 {{ estimate.priced }} · 缺价格分量 {{ estimate.unpriced }}；币种分列，不换汇合并。</div>
    <div>发送时价格版本：{{ estimate.versions.join('、') || '未记录' }}</div>
    <div v-for="snapshot in estimate.snapshots" :key="snapshot.version">{{ snapshot.source }} · 版本 {{ snapshot.version }} · 快照保存时点 {{ snapshot.saved_at }}</div>
  </div>
  <details v-if="!globalUsage && view.days.length" class="task-details">
    <summary>按实际调用日查看（与材料日期分别统计）</summary>
    <div v-for="row in view.days" :key="row.day">{{ row.day }} · SDK 尝试 {{ row.attempts }} · 已知输入 {{ row.input }} / 输出 {{ row.output }} token</div>
  </details>
  <details v-if="view.providers.length" :class="line">
    <summary>按发送时提供商 / 模型查看</summary>
    <div v-for="row in view.providers" :key="row.provider + ':' + row.model">{{ row.provider }} / {{ row.model }} · 指标 {{ row.records }} · SDK 尝试 {{ row.attempts }} · 已知输入 {{ row.input }} / 输出 {{ row.output }} token</div>
  </details>
</template>

<style scoped>
.usage-state { margin-top: 10px; font-weight: 600; font-size: 13px; }
.usage-line, .estimate-row { font-size: 12px; line-height: 1.9; overflow-wrap: anywhere; margin-top: 7px; }
.estimate-row { padding: 8px 10px; border: 1px solid var(--line-soft); border-radius: 6px; }
.usage-card .estimate-row { margin: 8px 0; line-height: 1.8; }
</style>
