"""Shape-preserving scalar interpolator, limited to the two real axis use cases."""
import numpy as np

class AxisCubic:
    def __init__(self, x, y, extrapolate=True):
        x, y = np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64)
        if x.ndim!=1 or y.shape!=x.shape or len(x)<2 or not (np.isfinite(x).all() and np.isfinite(y).all()):
            raise ValueError('Axis knots must be finite 1-D pairs')
        h = np.diff(x)
        if np.any(h<=0):
            raise ValueError('Axis coordinates must increase')
        sec = np.diff(y)/h
        d = np.zeros_like(x)
        d[0], d[-1] = sec[0], sec[-1]
        if len(h)>1:
            def endpoint(a,b,m,n):
                q=((2*a+b)*m-a*n)/(a+b)
                if np.sign(q)!=np.sign(m):
                    return 0.
                if np.sign(m)!=np.sign(n) and abs(q)>abs(3*m):
                    return 3*m
                return q
            d[0]=endpoint(h[0],h[1],sec[0],sec[1])
            d[-1]=endpoint(h[-1],h[-2],sec[-1],sec[-2])
            keep=(sec[:-1]!=0)&(np.sign(sec[:-1])==np.sign(sec[1:]))
            u,v=(2*h[1:]+h[:-1])[keep],(h[1:]+2*h[:-1])[keep]
            d[1:-1][keep]=1./((u/sec[:-1][keep]+v/sec[1:][keep])/(u+v))
        t=(d[:-1]+d[1:]-2*sec)/h
        self.x=x.copy()
        self.coeff=(y[:-1].copy(),d[:-1],(sec-d[:-1])/h-t,t/h)
        self.extrapolate=extrapolate

    def __call__(self, value):
        x=np.asarray(value,dtype=np.float64)
        idx=(np.searchsorted(self.x,x,side='right')-1).clip(0,len(self.x)-2)
        a,b,c,d=self.coeff
        r=x-self.x[idx]
        r2=r*r
        out=a[idx]+b[idx]*r+c[idx]*r2+d[idx]*(r2*r)
        if not self.extrapolate:
            out=np.where((x<self.x[0])|(x>self.x[-1]),np.nan,out)
        return out
