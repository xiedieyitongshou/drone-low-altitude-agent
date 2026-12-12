import { apiClient } from './client'
import type {
  MissionTaskCreateRequest,
  MissionTaskDetailResponse,
  MissionTaskListParams,
  MissionTaskListResponse,
  MissionTaskRecommendRequest,
  MissionTaskResponse,
  MissionTaskSelectWindowRequest,
  MissionTaskStatus,
  MissionTaskUpdateRequest,
} from '../types/missionTask'
import type { CruiseAssessmentResponse } from '../types/evaluation'
import type { RecommendationResponse } from '../types/recommendation'
import type { SearchContinuation } from '../types/recommendation'
import { beginSubmission, completeSubmission } from '../utils/idempotency'

export async function listMissionTasks(params: MissionTaskListParams = {}) {
  const response = await apiClient.get<MissionTaskListResponse>('/tasks', { params })
  return response.data
}

export async function createMissionTask(payload: MissionTaskCreateRequest, idempotencyKey?: string) {
  const response = await apiClient.post<MissionTaskResponse>('/tasks', payload, {
    headers: idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : undefined,
  })
  return response.data
}

export async function getMissionTask(taskId: string) {
  const response = await apiClient.get<MissionTaskDetailResponse>(
    `/tasks/${encodeURIComponent(taskId)}`,
  )
  return response.data
}

export async function updateMissionTask(taskId: string, payload: MissionTaskUpdateRequest) {
  const response = await apiClient.patch<MissionTaskResponse>(
    `/tasks/${encodeURIComponent(taskId)}`,
    payload,
  )
  return response.data
}

export async function updateMissionTaskStatus(taskId: string, status: MissionTaskStatus, expectedVersion: number) {
  const response = await apiClient.patch<MissionTaskResponse>(
    `/tasks/${encodeURIComponent(taskId)}/status`,
    { status, expected_version: expectedVersion },
  )
  return response.data
}

export async function evaluateMissionTask(taskId: string, expectedVersion: number) {
  const response = await apiClient.post<CruiseAssessmentResponse>(
    `/tasks/${encodeURIComponent(taskId)}/evaluate`,
    { expected_version: expectedVersion },
  )
  return response.data
}

export async function recommendMissionTaskWindows(
  taskId: string,
  expectedVersion: number,
  payload: MissionTaskRecommendRequest = {},
) {
  const submission = beginSubmission('task.recommend', taskId, {...payload, expected_version: expectedVersion, search_enabled: true})
  const response = await apiClient.post<RecommendationResponse>(
    `/tasks/${encodeURIComponent(taskId)}/recommend`,
    submission.payload,
    {headers: {'Idempotency-Key': submission.key}},
  )
  completeSubmission('task.recommend', taskId, submission.key)
  return response.data
}

export async function selectMissionTaskWindow(
  taskId: string,
  payload: MissionTaskSelectWindowRequest,
) {
  const submission = beginSubmission('task.select', taskId, payload)
  const response = await apiClient.post<MissionTaskResponse>(
    `/tasks/${encodeURIComponent(taskId)}/select-window`,
    payload,
    {headers: {'Idempotency-Key': submission.key}},
  )
  completeSubmission('task.select', taskId, submission.key)
  return response.data
}

export async function continueTaskRecommendation(taskId: string, searchId: string, payload: SearchContinuation) {
  const submission = beginSubmission(`task.continue.${searchId}`, taskId, payload)
  const response = await apiClient.post<RecommendationResponse>(`/tasks/${encodeURIComponent(taskId)}/recommend/continue`, payload,
    {params: {search_id: searchId}, headers: {'Idempotency-Key': submission.key}})
  completeSubmission(`task.continue.${searchId}`, taskId, submission.key)
  return response.data
}

export async function preflightCheckMissionTask(taskId: string, expectedVersion: number) {
  const response = await apiClient.post<CruiseAssessmentResponse>(
    `/tasks/${encodeURIComponent(taskId)}/preflight-check`,
    { expected_version: expectedVersion },
  )
  return response.data
}

export async function compareMissionTaskLocations(taskId: string, expectedVersion: number, minHours: number) {
  const submission = beginSubmission('task.compare', taskId, {expected_version: expectedVersion, min_window_hours: minHours})
  const response = await apiClient.post<RecommendationResponse>(`/tasks/${encodeURIComponent(taskId)}/compare`,
    submission.payload, {headers: {'Idempotency-Key': submission.key}})
  completeSubmission('task.compare', taskId, submission.key)
  return response.data
}
