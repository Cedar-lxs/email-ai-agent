<template>
  <div class="list-field">
    <div class="label">
      <strong>
        {{ label }}
        <em v-if="required">*</em>
      </strong>
      <el-button text type="primary" :icon="Plus" @click="add">新增</el-button>
    </div>
    <div v-for="(item, index) in modelValue" :key="index" class="row">
      <span>{{ ordered ? `${index + 1}.` : '•' }}</span>
      <el-input
        :model-value="item"
        :placeholder="placeholder"
        @update:model-value="update(index, $event)"
      />
      <el-button
        text
        type="danger"
        :icon="Delete"
        :disabled="required && modelValue.length === 1"
        @click="remove(index)"
      />
    </div>
    <button v-if="!modelValue.length" type="button" class="empty" @click="add">
      + 添加{{ label }}
    </button>
  </div>
</template>
<script setup>
import { Delete, Plus } from '@element-plus/icons-vue'
const props = defineProps({
  // 父表单按顺序维护的文本行，索引与界面中的行一一对应。
  modelValue: { type: Array, required: true },
  // label 是字段标题，placeholder 是每行的输入提示。
  label: String,
  placeholder: String,
  // ordered 控制是否编号，required 控制必填标记并禁止删除最后一行。
  ordered: Boolean,
  required: Boolean
})
// 通过父组件的双向绑定回传整个列表。
const emit = defineEmits(['update:modelValue'])
// 增删和编辑都提交新数组，父表单收到更新后可统一校验并保存本地草稿。
// 在已有条目末尾追加一行空输入框。
const add = () => emit('update:modelValue', [...props.modelValue, ''])
// 按索引移除行，相同内容的其他行仍会保留。
const remove = (index) =>
  emit(
    'update:modelValue',
    props.modelValue.filter((_, i) => i !== index)
  )
// 替换指定行并提交新数组，保留其余行的顺序。
const update = (index, value) => {
  const next = [...props.modelValue]
  next[index] = value
  emit('update:modelValue', next)
}
</script>
<style scoped>
.list-field {
  margin-bottom: 22px;
}
.label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  color: #344054;
  font-size: 14px;
}
.label em {
  color: #f56c6c;
  font-style: normal;
}
.row {
  display: grid;
  grid-template-columns: 24px 1fr 34px;
  align-items: center;
  gap: 7px;
  margin-bottom: 8px;
}
.row > span {
  color: #667085;
  text-align: right;
}
.empty {
  width: 100%;
  padding: 12px;
  border: 1px dashed #b9c7da;
  border-radius: 8px;
  background: #fafcff;
  color: #2563eb;
  cursor: pointer;
}
</style>
