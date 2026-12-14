/**
 * Local Deployment Service — Enterprise Model Deployment & Lifecycle Management.
 *
 * TypeScript client for /api/v1/local-deployments endpoints.
 * All types mirror the backend Pydantic schemas exactly.
 */

import { apiClient, getInMemoryAccessToken } from './apiClient';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface FeatureSchemaEntry {
  type: 'numeric' | 'categorical' | 'boolean' | 'text';
  categories?: string[] | null;
  min?: number | null;
  max?: number | null;
}

export type LocalDeploymentStatus =
  | 'CREATED'
  | 'STARTING'
  | 'DEPLOYING'
  | 'RUNNING'
  | 'READY'
  | 'FAILED'
  | 'STOPPING'
  | 'STOPPED';

export interface LogEntry {
  ts: string;
  msg: string;
  event?: string;
  severity?: string;
}

export type FeatureInputValue = string | number | boolean | null | undefined;
export type PredictionValue = string | number | boolean | null;

export interface LocalDeploymentResponse {
  deployment_id: string;
  job_id: string;
  model_id: string;
  model_version: string;
  artifact_id: string;
  name: string;
  status: LocalDeploymentStatus;
  algorithm: string;
  problem_type: string;
  dataset_id: string;
  target_column: string;
  feature_columns: string[];
  input_schema: Record<string, FeatureSchemaEntry>;
  configuration: Record<string, unknown>;
  error_message?: string | null;
  started_at?: string | null;
  stopped_at?: string | null;
  created_at: string;
  logs: LogEntry[];
  total_predictions: number;
  endpoint_path: string;
  sample_inputs?: Record<string, FeatureInputValue> | null;
  metrics?: Record<string, number> | null;
  dataset_name?: string | null;
  algorithm_display_name?: string | null;
  is_classroom_slot?: boolean;
}

export interface LocalDeploymentCreate {
  job_id: string;
  name?: string;
  configuration?: Record<string, unknown>;
}

export interface LocalDeploymentRedeploy {
  job_id?: string;
  model_id?: string;
  name?: string;
}

export interface LocalPredictRequest {
  inputs: Record<string, FeatureInputValue>;
}

export interface LocalPredictResponse {
  inference_id?: string;
  deployment_id: string;
  job_id: string;
  model_id: string;
  model_version: string;
  prediction: PredictionValue;
  probabilities?: Record<string, number> | null;
  confidence?: number | null;
  problem_type: string;
  latency_ms: number;
  timestamp: string;
  status: string;
}

export interface PredictionHistoryItem {
  id: string;
  deployment_id: string;
  model_id: string;
  model_version: string;
  inputs: Record<string, FeatureInputValue>;
  prediction: PredictionValue;
  confidence?: number | null;
  probabilities?: Record<string, number> | null;
  latency_ms: number;
  status: string;
  error_message?: string | null;
  created_at: string;
}

export interface ModelVersionOption {
  model_id: string;
  job_id?: string | null;
  version: string;
  algorithm: string;
  algorithm_display_name: string;
  registered_at: string;
  accuracy?: number | null;
  f1?: number | null;
  is_current: boolean;
}

export interface BatchPredictionPreviewRow {
  row_index: number;
  prediction: PredictionValue;
  confidence?: number | null;
  probabilities?: Record<string, number> | null;
}

export interface LocalBatchPredictResponse {
  deployment_id: string;
  total_samples: number;
  successful_predictions: number;
  failed_predictions: number;
  predictions_preview: BatchPredictionPreviewRow[];
  class_distribution?: Record<string, number> | null;
  avg_confidence?: number | null;
  latency_ms: number;
  download_url?: string | null;
  status: string;
  timestamp: string;
}


// ---------------------------------------------------------------------------
// Service
// ---------------------------------------------------------------------------

function request<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
  return apiClient.request<T>(endpoint, options);
}

export const LocalDeploymentService = {
  /**
   * Create a local deployment from a completed training job or registered model.
   * Returns RUNNING status if artifact is found and model loads successfully.
   */
  create: (
    source: string | { jobId?: string; modelId?: string; name?: string; configuration?: Record<string, unknown> },
    name = 'Local Deployment',
    configuration?: Record<string, unknown>
  ): Promise<LocalDeploymentResponse> => {
    let payload: Record<string, unknown>;
    if (typeof source === 'object' && source !== null) {
      payload = {
        job_id: source.jobId,
        model_id: source.modelId,
        name: source.name || name,
        configuration: source.configuration || configuration,
      };
    } else {
      payload = { job_id: source, name, configuration };
    }
    return request<LocalDeploymentResponse>('/local-deployments', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  /** List all deployments owned by the current user. */
  list: (): Promise<LocalDeploymentResponse[]> =>
    request<LocalDeploymentResponse[]>('/local-deployments'),

  /** Get a single deployment by ID. */
  get: (deploymentId: string): Promise<LocalDeploymentResponse> =>
    request<LocalDeploymentResponse>(`/local-deployments/${deploymentId}`),

  /** Start a STOPPED or FAILED deployment. */
  start: (deploymentId: string): Promise<LocalDeploymentResponse> =>
    request<LocalDeploymentResponse>(`/local-deployments/${deploymentId}/start`, {
      method: 'POST',
    }),

  /** Stop a RUNNING deployment (preserves model artifact). */
  stop: (deploymentId: string): Promise<LocalDeploymentResponse> =>
    request<LocalDeploymentResponse>(`/local-deployments/${deploymentId}/stop`, {
      method: 'POST',
    }),

  /** Restart a deployment. */
  restart: (deploymentId: string): Promise<LocalDeploymentResponse> =>
    request<LocalDeploymentResponse>(`/local-deployments/${deploymentId}/restart`, {
      method: 'POST',
    }),

  /** Redeploy a deployment, optionally upgrading to a new model version. */
  redeploy: (deploymentId: string, payload?: LocalDeploymentRedeploy): Promise<LocalDeploymentResponse> =>
    request<LocalDeploymentResponse>(`/local-deployments/${deploymentId}/redeploy`, {
      method: 'POST',
      body: payload ? JSON.stringify(payload) : undefined,
    }),

  /** Delete a deployment and its prediction history. */
  delete: (deploymentId: string): Promise<{ detail: string }> =>
    request<{ detail: string }>(`/local-deployments/${deploymentId}`, {
      method: 'DELETE',
    }),

  /** Execute a prediction against a RUNNING deployment with strict backend validation. */
  predict: (
    deploymentId: string,
    inputs: Record<string, unknown>
  ): Promise<LocalPredictResponse> =>
    request<LocalPredictResponse>(`/local-deployments/${deploymentId}/predict`, {
      method: 'POST',
      body: JSON.stringify({ inputs }),
    }),

  /** Fetch persisted prediction audit history for a deployment. */
  getPredictions: (deploymentId: string, limit = 50, offset = 0): Promise<PredictionHistoryItem[]> =>
    request<PredictionHistoryItem[]>(`/local-deployments/${deploymentId}/predictions?limit=${limit}&offset=${offset}`),

  /** Fetch available model versions for redeployment. */
  getVersions: (deploymentId: string): Promise<ModelVersionOption[]> =>
    request<ModelVersionOption[]>(`/local-deployments/${deploymentId}/versions`),

  /** List deployments created from a specific training job. */
  listForJob: (jobId: string): Promise<LocalDeploymentResponse[]> =>
    request<LocalDeploymentResponse[]>(`/jobs/${jobId}/local-deployments`),

  /** Execute high-throughput batch scoring from an uploaded CSV file. */
  predictBatch: (
    deploymentId: string,
    file: File,
    batchSize = 1000,
    returnProbabilities = true
  ): Promise<LocalBatchPredictResponse> => {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('batch_size', String(batchSize));
    formData.append('return_probabilities', String(returnProbabilities));
    return request<LocalBatchPredictResponse>(`/local-deployments/${deploymentId}/predict-batch`, {
      method: 'POST',
      body: formData,
    });
  },

  /** Execute batch prediction with a list of JSON records. */
  predictBatchJson: (
    deploymentId: string,
    data: Record<string, unknown>[],
    batchSize = 1000
  ): Promise<LocalBatchPredictResponse> =>
    request<LocalBatchPredictResponse>(`/local-deployments/${deploymentId}/predict-batch-json`, {
      method: 'POST',
      body: JSON.stringify({ data, batch_size: batchSize, return_probabilities: true }),
    }),

  /** Download pre-formatted template CSV for a deployment. */
  downloadTemplateCsv: async (deploymentId: string, filename = 'template.csv'): Promise<void> => {
    const token = getInMemoryAccessToken();
    const res = await fetch(apiClient.getUrl(`/local-deployments/${deploymentId}/template-csv`), {
      credentials: 'include',
      headers: {
        'X-ML-Auth': '1',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
    });
    if (!res.ok) throw new Error('Failed to generate template CSV');
    const blob = await res.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    window.URL.revokeObjectURL(url);
    document.body.removeChild(a);
  },

  /** Download generated enriched batch prediction CSV file with authentication. */
  downloadEnrichedCsv: async (downloadUrl: string, filename = 'enriched_predictions.csv'): Promise<void> => {
    const token = getInMemoryAccessToken();
    const finalUrl = apiClient.getUrl(downloadUrl);

    const res = await fetch(finalUrl, {
      credentials: 'include',
      headers: {
        'X-ML-Auth': '1',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
    });
    if (!res.ok) throw new Error(`Failed to download enriched CSV (${res.status} ${res.statusText})`);
    const blob = await res.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    window.URL.revokeObjectURL(url);
    document.body.removeChild(a);
  },

  /** Retrieve real-time statistical drift report and serving latency telemetry */
  getDriftReport: (deploymentId: string, minSamples = 50): Promise<DeploymentDriftReport> =>
    request<DeploymentDriftReport>(`/local-deployments/${deploymentId}/drift?min_samples=${minSamples}`),

  /** Run simulated drift with synthetic production samples in isolated simulation mode */
  simulateDrift: (deploymentId: string, shiftFactor = 2.5, targetFeature?: string): Promise<DeploymentDriftReport> => {
    const params = new URLSearchParams({ shift_factor: String(shiftFactor) });
    if (targetFeature) params.append('target_feature', targetFeature);
    return request<DeploymentDriftReport>(`/local-deployments/${deploymentId}/drift/simulate?${params.toString()}`, {
      method: 'POST',
    });
  },
};

export interface DistributionBinComparison {
  bin: string;
  baseline_pct: number;
  current_pct: number;
}

export interface RollingWindowTrend {
  window: string;
  sample_count: number;
  metric_value: number;
  psi: number;
  status: string;
}

export interface FeatureDriftDetail {
  feature: string;
  type: 'numeric' | 'categorical' | 'binary' | 'excluded_identifier' | 'excluded_temporal' | string;
  psi: number;
  status: 'STABLE' | 'MODERATE' | 'CRITICAL' | 'INSUFFICIENT_DATA' | 'EXCLUDED' | string;
  status_display?: string;
  test_name?: string;
  test_statistic?: number;
  p_value?: number | null;
  test_display?: string;
  importance?: number;
  ks_statistic?: number;
  baseline_mean?: number;
  current_mean?: number;
  baseline_mode?: string;
  distribution_comparison: DistributionBinComparison[];
}

export interface ServingTelemetry {
  total_requests: number;
  success_rate: number;
  error_count: number;
  p50_ms: number;
  p95_ms: number;
  p99_ms: number;
  avg_latency_ms: number;
  throughput_rps: number;
}

export interface DeploymentDrrainContext {
  primary_feature: string;
  primary_feature_importance: number;
  drifted_features: string[];
  severity: string;
  importance_weighted_score: number;
  guidance: string;
}

export interface DeploymentDriftReport {
  deployment_id: string;
  drift_detected: boolean;
  overall_status: 'HEALTHY' | 'MODERATE_SHIFT' | 'CRITICAL_DRIFT' | 'INSUFFICIENT_DATA' | string;
  overall_status_display?: string;
  insufficient_data?: boolean;
  sample_count: number;
  min_required: number;
  highest_psi: number;
  drifted_features: string[];
  drifted_features_count?: number;
  total_features_count?: number;
  drifted_share?: number;
  importance_weighted_drift_score?: number;
  retrain_recommended?: boolean;
  smoothing_constant?: number;
  performance_confirmed?: boolean;
  alert_badge_label?: string | null;
  live_performance?: Record<string, number | string | boolean | null> | null;
  drift_over_time?: Record<string, RollingWindowTrend[]>;
  retrain_context?: DeploymentDrrainContext | null;
  is_simulation?: boolean;
  features: Record<string, FeatureDriftDetail>;
  telemetry: ServingTelemetry;
  recommendation: string;
}


