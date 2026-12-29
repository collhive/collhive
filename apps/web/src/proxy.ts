import { type NextRequest, NextResponse } from "next/server";

export function proxy(request: NextRequest) {
  const session = request.cookies.get("collhive_web_session");
  if (!session) {
    const loginUrl = new URL("/login", request.url);
    return NextResponse.redirect(loginUrl);
  }
  return NextResponse.next();
}

export const config = {
  // Exempt: Next.js internals, static assets, all /api/auth/web/* AND
  // /api/auth/local/* routes (local login/setup calls must
  // reach the backend unauthenticated, exactly like the OIDC ones already
  // did), the one-time /setup/{token} page + its POST (a brand
  // new local account has no session yet), the /signed-out landing page,
  // and the /login page itself (must all be reachable without a session
  // cookie). The install files are public too: the manifest, the service worker
  // (a redirect would make its registration fail), the offline page and the
  // icons, none of which holds user data.
  matcher: [
    "/((?!_next/static|_next/image|favicon\\.ico|manifest\\.webmanifest$|sw\\.js$|offline\\.html$|icons/|api/auth/web/|api/auth/local/|signed-out|login|setup/).*)",
  ],
};
