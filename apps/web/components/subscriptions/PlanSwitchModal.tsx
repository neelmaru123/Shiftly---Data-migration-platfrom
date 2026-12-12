'use client';

import React, { useState, useEffect } from 'react';
import { Check, Lock, Sparkles, X, ArrowRight, ShieldCheck } from 'lucide-react';
import subscriptionService from '../../services/subscriptionService';
import { PlanResponse } from '../../types/subscription';
import toast from 'react-hot-toast';

interface PlanSwitchModalProps {
  isOpen: boolean;
  onClose: () => void;
  currentPlanSlug?: string;
  triggeredFeatureNotice?: string;
  onPlanChanged?: () => void;
}

export const PlanSwitchModal: React.FC<PlanSwitchModalProps> = ({
  isOpen,
  onClose,
  currentPlanSlug = 'free',
  triggeredFeatureNotice,
  onPlanChanged,
}) => {
  const [plans, setPlans] = useState<PlanResponse[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [switchingSlug, setSwitchingSlug] = useState<string | null>(null);

  useEffect(() => {
    if (!isOpen) return;
    let isMounted = true;
    setLoading(true);
    subscriptionService
      .listPlans()
      .then((data) => {
        if (isMounted) setPlans(data);
      })
      .catch((err) => {
        console.error('Failed to load plans:', err);
      })
      .finally(() => {
        if (isMounted) setLoading(false);
      });

    return () => {
      isMounted = false;
    };
  }, [isOpen]);

  if (!isOpen) return null;

  const handleSelectPlan = async (slug: string) => {
    if (slug === currentPlanSlug) return;
    try {
      setSwitchingSlug(slug);
      await subscriptionService.selectPlan(slug);
      toast.success(`Successfully switched to ${slug.toUpperCase()} plan!`);
      if (onPlanChanged) onPlanChanged();
      onClose();
    } catch (err: any) {
      const msg = err?.response?.data?.detail?.message || err?.response?.data?.detail || err?.message || 'Failed to switch plan';
      toast.error(msg);
    } finally {
      setSwitchingSlug(null);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/80 backdrop-blur-sm animate-in fade-in duration-200">
      <div className="relative w-full max-w-4xl bg-zinc-950 border border-zinc-800 p-6 md:p-8 text-white shadow-2xl font-mono">
        {/* Close Button */}
        <button
          onClick={onClose}
          className="absolute top-4 right-4 p-2 text-zinc-400 hover:text-white hover:bg-zinc-900 border border-transparent hover:border-zinc-700 transition"
        >
          <X className="w-5 h-5" />
        </button>

        {/* Modal Header */}
        <div className="space-y-2 mb-6">
          <div className="inline-flex items-center gap-1.5 px-3 py-1 bg-sky-500/10 border border-sky-400/30 text-sky-400 text-xs font-bold uppercase tracking-wider">
            <Sparkles className="w-3.5 h-3.5" />
            <span>SUBSCRIPTION TIERS & ENTITLEMENTS</span>
          </div>
          <h2 className="text-2xl font-bold tracking-tight text-white font-sans uppercase">
            Select Migration Subscription Plan
          </h2>
          <p className="text-xs text-zinc-400 max-w-xl leading-relaxed">
            Choose a tier to unlock higher multi-database consolidation quotas and additional database engines.
          </p>

          {triggeredFeatureNotice && (
            <div className="p-3 bg-amber-500/10 border border-amber-500/30 text-amber-300 text-xs flex items-center gap-2 mt-2">
              <Lock className="w-4 h-4 shrink-0" />
              <span>{triggeredFeatureNotice}</span>
            </div>
          )}
        </div>

        {/* Plan Cards Grid */}
        {loading ? (
          <div className="py-16 text-center text-xs text-zinc-500">
            <div className="w-6 h-6 border-2 border-sky-400 border-t-transparent animate-spin mx-auto mb-2" />
            Loading plan configurations...
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
            {plans.map((p) => {
              const isCurrent = p.slug === currentPlanSlug;
              const isEnterprise = p.slug === 'enterprise';
              const isPro = p.slug === 'pro';

              return (
                <div
                  key={p.id}
                  className={`relative flex flex-col justify-between p-4 border transition-all ${
                    isCurrent
                      ? 'border-sky-400 bg-sky-950/20 ring-1 ring-sky-400/50'
                      : isPro
                      ? 'border-emerald-500/40 bg-zinc-900/60 hover:border-emerald-400'
                      : isEnterprise
                      ? 'border-purple-500/40 bg-zinc-900/60 hover:border-purple-400'
                      : 'border-zinc-800 bg-zinc-900/30 hover:border-zinc-700'
                  }`}
                >
                  {isCurrent && (
                    <div className="absolute -top-2.5 right-3 px-2 py-0.5 bg-sky-400 text-black text-[10px] font-bold uppercase">
                      ACTIVE PLAN
                    </div>
                  )}

                  <div className="space-y-3">
                    <div>
                      <h3 className="text-sm font-bold text-white uppercase">{p.name}</h3>
                      <p className="text-[11px] text-zinc-400 mt-1 line-clamp-2">{p.description}</p>
                    </div>

                    <div className="pt-2 border-t border-zinc-800/80 space-y-1.5 text-xs">
                      <div className="flex items-center justify-between text-zinc-300">
                        <span className="text-zinc-500 text-[11px]">Source DBs / Agent:</span>
                        <span className="font-bold text-sky-400">
                          {p.max_sources_per_agent >= 50 ? 'Unlimited' : `Up to ${p.max_sources_per_agent}`}
                        </span>
                      </div>

                      <div className="flex items-center justify-between text-zinc-300">
                        <span className="text-zinc-500 text-[11px]">Total Account DBs:</span>
                        <span className="font-bold text-white">{p.max_total_sources}</span>
                      </div>

                      <div className="pt-2">
                        <div className="text-[11px] text-zinc-500 mb-1">Supported Engines:</div>
                        <div className="flex flex-wrap gap-1">
                          {p.allowed_source_types.includes('*') ? (
                            <span className="px-1.5 py-0.5 bg-purple-500/20 text-purple-300 text-[10px] border border-purple-500/30">
                              All Engines (*)
                            </span>
                          ) : (
                            p.allowed_source_types.map((type) => (
                              <span
                                key={type}
                                className="px-1.5 py-0.5 bg-zinc-800 text-zinc-300 text-[10px] border border-zinc-700 uppercase"
                              >
                                {type}
                              </span>
                            ))
                          )}
                        </div>
                      </div>

                      <div className="pt-2">
                        <div className="text-[11px] text-zinc-500 mb-1">Topologies:</div>
                        <div className="text-[10px] text-zinc-300">
                          {p.max_sources_per_agent === 1 && '1:1 Direct Mapping'}
                          {p.max_sources_per_agent === 2 && '1:1 Direct, 2:1 Merge'}
                          {p.max_sources_per_agent === 3 && '1:1, 2:1, 3:1 Multi-Merge'}
                          {p.max_sources_per_agent >= 50 && '1:1, 2:1, 3:1, Custom N:1'}
                        </div>
                      </div>
                    </div>
                  </div>

                  <div className="pt-4 mt-4 border-t border-zinc-800/80">
                    <button
                      onClick={() => handleSelectPlan(p.slug)}
                      disabled={isCurrent || switchingSlug !== null}
                      className={`w-full py-2 px-3 text-xs font-bold uppercase transition flex items-center justify-center gap-1.5 ${
                        isCurrent
                          ? 'bg-zinc-800 text-zinc-500 cursor-default'
                          : 'bg-white text-black hover:bg-sky-400 hover:text-black'
                      }`}
                    >
                      {switchingSlug === p.slug ? (
                        <div className="w-3.5 h-3.5 border-2 border-black border-t-transparent animate-spin" />
                      ) : isCurrent ? (
                        <>
                          <Check className="w-3.5 h-3.5" />
                          <span>Active</span>
                        </>
                      ) : (
                        <>
                          <span>Select Plan</span>
                          <ArrowRight className="w-3.5 h-3.5" />
                        </>
                      )}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        <div className="mt-6 pt-4 border-t border-zinc-900 flex items-center justify-between text-[11px] text-zinc-500">
          <div className="flex items-center gap-1.5">
            <ShieldCheck className="w-4 h-4 text-emerald-400" />
            <span>Zero Raw Data Ingestion Policy strictly preserved across all tiers.</span>
          </div>
          <button
            onClick={onClose}
            className="text-zinc-400 hover:text-white underline underline-offset-4"
          >
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
};

export default PlanSwitchModal;

