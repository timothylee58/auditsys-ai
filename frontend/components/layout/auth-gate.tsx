"use client";

import { useRouter } from "next/navigation";
import { Fragment, useEffect, useState } from "react";
import { getSupabaseClient } from "@/lib/supabase";

export function AuthGate({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const [userId, setUserId] = useState<string | null>(null);

  useEffect(() => {
    const supabase = getSupabaseClient();
    if (!supabase) {
      router.replace("/login");
      return;
    }

    // INITIAL_SESSION restores a persisted login. Later events also cover
    // sign-out and a change of user in another tab.
    const { data: { subscription } } = supabase.auth.onAuthStateChange((_event, session) => {
      setUserId(session?.user.id ?? null);
      if (!session) router.replace("/login");
    });
    return () => subscription.unsubscribe();
  }, [router]);

  if (!userId) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-ink text-sm text-zinc-400">
        Checking session…
      </div>
    );
  }

  // Clear the previous user's page data when the active account changes.
  return <Fragment key={userId}>{children}</Fragment>;
}
