'use client'

import useSWR from 'swr'

import { api } from '@/lib/api'
import type { InstanceSettings } from '@/types'

/**
 * Whether the instance lets files that are not media be uploaded (Instance
 * Settings, "Allow non-media file types"). False until the settings answer.
 *
 * It only shapes what the interface offers, such as which files the picker
 * shows and which files a drop keeps. A drop uses the value already loaded and
 * fetches nothing, so a drop made before the settings answer treats files
 * that are not media as not allowed and skips them. The server checks every
 * upload.
 * The key is the one the sidebar and the settings page read, so a change an
 * admin saves there reaches this without a request of its own.
 */
export function useAllowNonMediaUploads(): boolean {
  const { data } = useSWR<InstanceSettings>(
    '/instance/settings',
    () => api.get<InstanceSettings>('/instance/settings'),
  )
  return data?.allow_non_media_uploads === true
}
