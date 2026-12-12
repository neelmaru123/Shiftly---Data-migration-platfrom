export interface PlanResponse {
  id: string;
  name: string;
  slug: string;
  description?: string | null;
  max_sources_per_agent: number;
  max_total_sources: number;
  allowed_source_types: string[];
  can_use_custom_topology: boolean;
  is_default: boolean;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface UserSubscriptionResponse {
  id: string;
  user_id: string;
  status: string;
  assigned_by: string;
  expires_at?: string | null;
  plan: PlanResponse;
  current_sources_count: number;
  current_agents_count: number;
  max_sources_per_agent: number;
  max_total_sources: number;
  allowed_source_types: string[];
  can_use_custom_topology: boolean;
}

export interface PlanSelectPayload {
  plan_slug: string;
}

