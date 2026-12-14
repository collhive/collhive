"use client";

import Link from "next/link";
import { useState } from "react";
import { type BtnSize, type BtnVariant, btnStyle } from "./Btn";

/**
 * A link that looks like a `Btn` (same variants and sizes), for navigation
 * that should be a real anchor: open in a new tab, copy the address, middle
 * click.
 */
export function BtnLink({
  variant = "secondary",
  size = "sm",
  href,
  children,
  ...props
}: {
  variant?: BtnVariant;
  size?: BtnSize;
  href: string;
} & Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, "href">) {
  const [hovered, setHovered] = useState(false);
  return (
    <Link
      href={href}
      className="inline-flex items-center gap-2 rounded-none text-xs font-semibold"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      style={btnStyle(variant, size, hovered)}
      {...props}
    >
      {children}
    </Link>
  );
}
