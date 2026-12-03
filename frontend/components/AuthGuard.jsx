"use client";

import { useAuth } from "../context/AuthContext";
import { useRouter, usePathname } from "next/navigation";
import { useEffect } from "react";

const PUBLIC_AUTH_ROUTES = new Set([
  "/login",
  "/register",
  "/email-password",
  "/phone-login",
  "/forgot-password",
  "/reset-password",
  "/verify-email",
]);

export default function AuthGuard({ children }) {
  const { status } = useAuth();
  const router = useRouter();
  const pathname = usePathname();
  const isAuthPage = PUBLIC_AUTH_ROUTES.has(pathname);

  useEffect(() => {
    if (status === "initializing") return;

    if (status === "unauthenticated" && !isAuthPage) {
      router.replace("/login");
    } else if (status === "authenticated" && isAuthPage) {
      router.replace("/");
    }
  }, [status, router, isAuthPage]);

  if (status === "initializing") {
    return (
      <div className="flex items-center justify-center min-h-screen bg-black">
        <div className="w-8 h-8 border-2 border-white/20 border-t-white rounded-full animate-spin"></div>
      </div>
    );
  }

  if (status === "authenticated" && isAuthPage) {
    return null;
  }

  if (status === "unauthenticated" && !isAuthPage) {
    return null;
  }

  return children;
}
