'use client';

import { useState, useEffect, useCallback } from 'react';
import { UserSubscriptionResponse } from '../types/subscription';
import subscriptionService from '../services/subscriptionService';

export function useSubscription() {
  const [subscription, setSubscription] = useState<UserSubscriptionResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const fetchSubscription = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const data = await subscriptionService.getMySubscription();
      setSubscription(data);
    } catch (err: any) {
      console.warn('Subscription fetch notice:', err?.response?.data?.detail || err?.message);
      setError(err?.response?.data?.detail || 'Failed to load subscription status');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchSubscription();
  }, [fetchSubscription]);

  const canSelectSourceCount = useCallback(
    (count: number): boolean => {
      if (!subscription) return true; // optimistic while loading
      return count <= subscription.max_sources_per_agent;
    },
    [subscription]
  );

  const isEngineAllowed = useCallback(
    (engineType: string): boolean => {
      if (!subscription) return true;
      const allowed = subscription.allowed_source_types || [];
      if (allowed.includes('*')) return true;
      return allowed.map((t) => t.toLowerCase()).includes(engineType.toLowerCase());
    },
    [subscription]
  );

  return {
    subscription,
    loading,
    error,
    reload: fetchSubscription,
    canSelectSourceCount,
    isEngineAllowed,
    maxSourcesPerAgent: subscription?.max_sources_per_agent ?? 1,
    allowedSourceTypes: subscription?.allowed_source_types ?? ['postgresql', 'mysql'],
    canUseCustomTopology: subscription?.can_use_custom_topology ?? false,
    planSlug: subscription?.plan?.slug ?? 'free',
    planName: subscription?.plan?.name ?? 'Starter / Free',
  };
}

