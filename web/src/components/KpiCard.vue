<script setup>
defineProps({
  k: { type: String, default: '' },
  v: { type: [String, Number], default: '—' },
  s: { type: String, default: '' },
  tone: { type: String, default: '' },   // '' | blue | green | warn | ok
  valueTone: String,
  icon: { type: String, default: '' }
})

</script>

<template>
  <div class="card kpi" :class="tone">
    <div class="k">
      {{ k }}<span v-if="icon" style="margin-left: 4px; opacity: .7">{{ icon }}</span>
    </div>
    <div class="v" :class="valueTone ?? (tone === 'warn' ? '' : tone)">{{ v }}</div>
    <div v-if="s" class="s">{{ s }}</div>
    <slot />
  </div>
</template>
