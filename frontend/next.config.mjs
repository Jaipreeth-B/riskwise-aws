/** @type {import('next').NextConfig} */
const nextConfig = {
  // Static export: the build output (out/) is uploaded to S3 and served by CloudFront.
  output: "export",
  trailingSlash: true,
  images: { unoptimized: true },
  reactStrictMode: true,
};

export default nextConfig;
