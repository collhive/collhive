import { appManifest } from "@collhive/brand/pwa";
import type { MetadataRoute } from "next";

export default function manifest(): MetadataRoute.Manifest {
  return appManifest("studio");
}
