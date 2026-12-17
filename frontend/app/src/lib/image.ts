// 图片上传客户端预检（P1-B09）：与后端默认限制保持一致，最终校验/净化以服务端为准。

export const ACCEPTED_IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/webp'] as const

export const IMAGE_ACCEPT = ACCEPTED_IMAGE_TYPES.join(',')

export const MAX_IMAGE_BYTES = 5 * 1024 * 1024

export const IMAGE_PRIVACY_NOTICE =
  '图片仅用于本次诊断，不保存到服务器；上传前会去除 EXIF/定位等元数据并压缩为 JPEG，再发送给视觉模型。点击 ✕ 可随时清除预览。'

export interface ImageFileLike {
  name?: string
  type: string
  size: number
}

export type ImageValidationResult = { ok: true } | { ok: false; message: string }

export function validateImageFile(file: ImageFileLike): ImageValidationResult {
  if (!ACCEPTED_IMAGE_TYPES.includes(file.type as (typeof ACCEPTED_IMAGE_TYPES)[number])) {
    return { ok: false, message: '仅支持 JPEG / PNG / WebP 格式的图片' }
  }
  if (file.size <= 0) {
    return { ok: false, message: '图片内容为空，请重新选择' }
  }
  if (file.size > MAX_IMAGE_BYTES) {
    return { ok: false, message: '图片不能超过 5MB，请压缩或换一张图片' }
  }
  return { ok: true }
}
