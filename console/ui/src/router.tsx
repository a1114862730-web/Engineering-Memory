// 极简 hash router（#/path -> path；无额外依赖）
import { useEffect, useState } from "react";

export function useHashRoute(): string {
  const [path, setPath] = useState(() => {
    const h = window.location.hash.replace(/^#/, "");
    return h || "/overview";
  });
  useEffect(() => {
    const onChange = () => {
      const h = window.location.hash.replace(/^#/, "");
      setPath(h || "/overview");
    };
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return path;
}

export function navigate(path: string): void {
  window.location.hash = path;
}
