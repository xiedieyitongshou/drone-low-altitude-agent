import type { MultiLocationComparisonResponse } from './comparison'
import type {
  HourlyAssessment,
  TaskType,
  WarningDataBundle,
  WeatherHourData,
} from './evaluation'

export type RecommendationRequest = {
  start_time?: string | null
  end_time?: string | null
  risk_policy?: 'non_prohibited' | 'suitable_only'
  allow_location_change?: boolean | null
  candidate_locations?: string[]
  location: string
  date: string
  task_type: TaskType
  purpose?: string | null
  scan_hours: number
  min_window_hours: number
}

export type RecommendationWindow = {
  window_id?: string | null
  recommendation_id?: string | null
  location?: string | null
  location_id?: string | null
  source_stage?: string | null
  rank: number
  start_time: string
  end_time: string
  duration_hours: number
  overall_decision: string
  risk_score: number
  reasons: string[]
  hourly_assessment: HourlyAssessment[]
}

export type RecommendationResponse = {
  comparison?: MultiLocationComparisonResponse | null
  search?: RecommendationSearch | null
  message?: string
  requires_clarification?: boolean
  location_results?: Array<{location: string; status: string; message?: string}>
  request: Record<string, string | number | null>
  weather?: {
    location: Record<string, string | null>
    update_time?: string | null
    hourly_weather: WeatherHourData[]
  } | null
  warnings?: WarningDataBundle | null
  recommendation: {
    strategy: {
      min_window_hours: number
      sort_rules: string[]
    }
    recommended_windows: RecommendationWindow[]
    total_candidates: number
  }
}

export type RecommendationSearch = {
  search_kind?: string
  primary_locations?: string[]
  search_id: string
  search_revision: number
  flow_status: string
  outcome: string | null
  allow_location_change: boolean | null
  candidate_locations: string[]
  alternative_search_count: number
  expires_at: string
  task_id?: string | null
  range_start?: string | null
  range_end?: string | null
}

export type SearchContinuation = {
  search_revision: number
  expected_version?: number
  allow_location_change?: boolean | null
  candidate_locations?: string[]
}
