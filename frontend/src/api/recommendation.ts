import { apiClient } from './client'
import type {
  RecommendationRequest,
  RecommendationResponse,
  SearchContinuation,
} from '../types/recommendation'

export async function recommendExecutionWindows(payload: RecommendationRequest) {
  const response = await apiClient.post<RecommendationResponse>(
    '/cruise/recommend',
    payload,
  )
  return response.data
}

export async function startRecommendationSearch(payload: RecommendationRequest, key: string) {
  return (await apiClient.post<RecommendationResponse>('/cruise/recommend/search', payload, {headers: {'Idempotency-Key': key}})).data
}

export async function readRecommendationSearch(searchId: string) {
  return (await apiClient.get<RecommendationResponse>(`/cruise/recommend/search/${encodeURIComponent(searchId)}`)).data
}

export async function continueRecommendationSearch(searchId: string, payload: SearchContinuation, key: string) {
  return (await apiClient.post<RecommendationResponse>(`/cruise/recommend/search/${encodeURIComponent(searchId)}/continue`, payload,
    {headers: {'Idempotency-Key': key}})).data
}
