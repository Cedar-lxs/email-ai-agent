import request from '@/utils/request'

export const casesApi = {
  // 根据来源邮件或关键词检索历史售后案例，可按问题类型缩小范围。
  search(params) {
    // 查询条件放入 JSON，避免关键词和邮件标识进入 API 的访问日志。
    return request.post('/cases/search', params)
  }
}
