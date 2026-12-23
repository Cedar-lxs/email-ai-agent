import request from '@/utils/request'

export const knowledgeApi = {
  // 获取知识文件清单和当前检索索引的状态。
  getOverview() {
    return request.get('/knowledge')
  },

  // 批量上传文件并触发索引重建，进度回调只反映文件传输进度。
  upload(files, onProgress) {
    // 同一批文件重复使用 files 字段，后端通过 getlist 一次取出全部文件。
    const form = new FormData()
    files.forEach((file) => form.append('files', file.raw || file))
    return request.post('/knowledge/upload', form, {
      timeout: 120000,
      onUploadProgress: onProgress
    })
  },

  // 按知识库内的相对路径删除文件，随后重建索引。
  delete(names) {
    return request.post('/knowledge/delete', { names }, { timeout: 120000 })
  },

  // 用现有知识文件重新生成检索索引。
  rebuild() {
    return request.post('/knowledge/rebuild', null, { timeout: 120000 })
  },

  // 预览只校验内容并生成 Markdown，创建或更新条目时才会写入知识库。
  previewArticle(article) {
    return request.post('/knowledge/articles/preview', article)
  },

  // 将表单创建为 Markdown 知识文件，并更新检索索引。
  createArticle(article) {
    return request.post('/knowledge/articles', article, { timeout: 120000 })
  },

  // 按文件名读取可回填到编辑表单的结构化条目。
  getArticle(filename) {
    return request.get(`/knowledge/articles/${encodeURIComponent(filename)}`)
  },

  // 用原文件名定位待更新的条目，保存后重建索引。
  updateArticle(filename, article) {
    return request.put(`/knowledge/articles/${encodeURIComponent(filename)}`, article, {
      timeout: 120000
    })
  }
}
