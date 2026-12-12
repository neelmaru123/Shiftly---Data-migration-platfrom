import apiClient from './axios';
import { PlanResponse, UserSubscriptionResponse } from '../types/subscription';

export const subscriptionService = {
  /**
   * Fetch all active subscription plan tiers
   */
  async listPlans(): Promise<PlanResponse[]> {
    const response = await apiClient.get<PlanResponse[]>('/subscriptions/plans');
    return response.data;
  },

  /**
   * Fetch authenticated user's current subscription and live quotas
   */
  async getMySubscription(): Promise<UserSubscriptionResponse> {
    const response = await apiClient.get<UserSubscriptionResponse>('/subscriptions/me');
    return response.data;
  },

  /**
   * Switch the active plan for the authenticated user
   */
  async selectPlan(planSlug: string): Promise<UserSubscriptionResponse> {
    const response = await apiClient.put<UserSubscriptionResponse>('/subscriptions/me/select-plan', {
      plan_slug: planSlug,
    });
    return response.data;
  },
};

export default subscriptionService;

