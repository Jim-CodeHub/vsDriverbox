/* Compile for x86-64 with contraction disabled; keep the float32 map and
   OpenCV INTER_LINEAR's 5-bit coordinates and border rounding byte-exact. */
#include <stdint.h>
typedef float float4 __attribute__((vector_size(16)));

static inline int quantize(float value) {
    return __builtin_ia32_cvtss2si((float4){value * 32.0f, 0, 0, 0});
}

static inline uint8_t pixel(const uint8_t *src, int stride, int height, int width,
                            int qx, int qy) {
    int x = qx >> 5, y = qy >> 5, fx = qx & 31, fy = qy & 31;
    int a = 0, b = 0, c = 0, d = 0;
    if ((unsigned)x < (unsigned)(width-1) && (unsigned)y < (unsigned)(height-1)) {
        const uint8_t *p = src + (intptr_t)y * stride + x;
        a=p[0]; b=p[1]; c=p[stride]; d=p[stride+1];
    } else {
        if ((unsigned)y < (unsigned)height) {
            const uint8_t *p = src + (intptr_t)y * stride;
            if ((unsigned)x < (unsigned)width) a=p[x];
            if ((unsigned)(x+1) < (unsigned)width) b=p[x+1];
        }
        if ((unsigned)(y+1) < (unsigned)height) {
            const uint8_t *p = src + (intptr_t)(y+1) * stride;
            if ((unsigned)x < (unsigned)width) c=p[x];
            if ((unsigned)(x+1) < (unsigned)width) d=p[x+1];
        }
    }
    int top=a*32+(b-a)*fx, bottom=c*32+(d-c)*fx;
    return (uint8_t)((top*32+(bottom-top)*fy+512)>>10);
}

static inline float shifted_row(float y, const float *shift, int h, int row0) {
    float lo = y < 0 ? 0 : (y > h-1 ? (float)(h-1) : y);
    int i=(int)lo, j=i < h-1 ? i+1 : i;
    float interpolated=shift[i]+(lo-i)*(shift[j]-shift[i]);
    return (float)row0+interpolated;
}

/* Each worker owns independent output columns. Small 2-D tiles keep both
   the transposed source and row-major output resident in the CPU cache. */
__declspec(dllexport) void sample_grid(
    const uint8_t *src, int stride, int sh, int sw, int col0, int row0,
    const float *shifts, int nshift, const float *base, const float *weight,
    const float *delta, uint8_t *out, int width, int rows, int x0, int x1) {
    for (int xb=x0; xb<x1; xb+=32) {
        int xe=xb+32 < x1 ? xb+32 : x1;
        for (int yb=0; yb<rows; yb+=32) {
            int ye=yb+32 < rows ? yb+32 : rows;
            for (int iy=yb; iy<ye; ++iy) {
                uint8_t *dst=out+(intptr_t)iy*width;
                float z=base[iy];
                if (!delta) {
                    int qx=quantize((float)col0-z);
                    float y=shifted_row(z,shifts,nshift,row0);
                    for (int x=xb; x<xe; ++x)
                        dst[x]=pixel(src,stride,sh,sw,qx,quantize(y+(float)x));
                } else {
                    float w=weight[iy];
                    for (int x=xb; x<xe; ++x) {
                        float yy=z+w*delta[x];
                        int qx=quantize((float)col0-yy);
                        int qy=quantize(shifted_row(yy,shifts,nshift,row0)+(float)x);
                        dst[x]=pixel(src,stride,sh,sw,qx,qy);
                    }
                }
            }
        }
    }
}

/* Nonseparable head: apply both smooth displacement profiles once. The column
   index is global within the band, even when a worker writes just a tile.
   Build with -ffp-contract=off to match the float32 reference operations. */
__declspec(dllexport) void sample_head(
    const uint8_t *src, int stride, int sh, int sw, int col0, int row0,
    const float *shifts, int nshift, const float *base, const float *weight,
    const float *delta, uint8_t *out, int width, int rows, int x0, int x1,
    const float *lateral, const float *gain, const float *arc, const float *curve) {
    for (int xb=x0; xb<x1; xb+=32) {
        int xe=xb+32 < x1 ? xb+32 : x1;
        for (int yb=0; yb<rows; yb+=32) {
            int ye=yb+32 < rows ? yb+32 : rows;
            for (int iy=yb; iy<ye; ++iy) {
                uint8_t *dst=out+(intptr_t)iy*width;
                const float b=base[iy], w=weight[iy], g=gain[iy];
                for (int x=xb; x<xe; ++x) {
                    float yy=b+w*delta[x];
                    if (arc) yy+=curve[iy]*arc[x];
                    const float sx=(float)col0-yy;
                    const float sy=(shifted_row(yy,shifts,nshift,row0)+(float)x)+g*lateral[x];
                    dst[x]=pixel(src,stride,sh,sw,quantize(sx),quantize(sy));
                }
            }
        }
    }
}

/* R2 uses separable axes per exposure. Clamp the float maps before 5-bit
   quantisation exactly as on the OpenCV path. Reflect the quantised column
   for reverse travel, avoiding a full-frame mirrored temporary. */
static inline int clamp_coord(double coord, int n) {
    float z=(float)coord;
    return quantize(z < 0.f ? 0.f : (z > n-1 ? (float)(n-1) : z));
}
__declspec(dllexport) void sample_axes(
    const uint8_t *src, int stride, int sh, int sw, const double *fx, const double *fy,
    const double *offx, const double *offy, uint8_t *out, int width,
    int y0, int y1, int reflect) {
    for (int y=y0; y<y1; ++y) {
        uint8_t *dst=out+(intptr_t)y*width;
        const double a=offx[y], b=fy[y];
        for (int x=0; x<width; ++x) {
            int ix=clamp_coord(fx[x]+a,sw);
            int iy=clamp_coord(b+offy[x],sh);
            if (reflect) ix=(sw-1)*32-ix;
            dst[x]=pixel(src,stride,sh,sw,ix,iy);
        }
    }
}
