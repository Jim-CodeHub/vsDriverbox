"""Small residual motion at a Step cut. Use a profile, not a 2-D optical flow."""
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np

_MATCH_POOLS = {}
_MATCH_POOL_LOCK = threading.Lock()


def _match_pool(workers):
    with _MATCH_POOL_LOCK:
        pool = _MATCH_POOLS.get(workers)
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='box-seam-match')
            _MATCH_POOLS[workers] = pool
        return pool

def _limit(v, rate):
    ramp = np.arange(v.size, dtype=np.float64)*rate
    def envelope(x):
        forward = np.minimum.accumulate(x-ramp)+ramp
        return np.minimum.accumulate((forward+ramp)[::-1])[::-1]-ramp
    return ((envelope(v)-envelope(-v))*.5).astype(np.float32)

def _spread(total, radius):
    r = int(radius)
    return cv2.boxFilter(total, -1, (2*r+1,1), normalize=True, borderType=cv2.BORDER_REPLICATE)

def _matches(reduced,half,spacing,reach,threshold,width):
    """Pool the same column products across neighbouring overlapping windows."""
    a,b=reduced
    count=a.shape[1]
    centers=np.arange(half,count-half,spacing)
    if not centers.size:
        return np.empty(0), np.empty(0)
    template=a[reach:-reach]
    def pool(x):
        summed=cv2.reduce(x,0,cv2.REDUCE_SUM,dtype=cv2.CV_64F)[0]
        prefix=np.r_[0.,np.cumsum(summed)]
        return prefix[centers+half]-prefix[centers-half]
    norm=pool(template*template)
    size=len(template)*2*half
    valid=norm-pool(template)**2/size>=.25*size
    values=[]
    def one_shift(i):
        part=b[i:i+len(template)]
        return pool(template*part)/np.sqrt(np.maximum(1.e-10,norm*pool(part*part)))
    workers = max(1, min(16, int(os.environ.get('BOX_SEAM_MATCH_WORKERS', '8'))))
    if workers > 1 and template.shape[1] >= 1000 and template.size >= 200000 and 2*reach+1 >= 4:
        # Each shift writes its own result; list(map()) preserves shift order, so
        # the aggregated cost array is bit-identical to the serial loop.
        values = list(_match_pool(workers).map(one_shift, range(2*reach+1)))
    else:
        for i in range(2*reach+1):
            values.append(one_shift(i))
    cost=np.array(values)
    row=cost.argmax(0)
    col=np.arange(len(row))
    k=row.clip(1,2*reach-1)
    l,m,r=cost[k-1,col],cost[k,col],cost[k+1,col]
    main=np.abs(np.arange(len(cost))[:,None]-k[None,:])<=2
    rival=np.where(main,-1.,cost).max(axis=0)
    valid &= (row==k)&(m>=threshold)&(rival<=m-.04)
    move=k-reach+.5*(l-r)/np.minimum(-1.e-7,l-2*m+r)
    return centers[valid]*width/count,move[valid]


def _part(ref, other, center, radius):
    # All columns along a short vertical strip contribute to a common fit.
    width = ref.shape[1]
    crop = slice(center-radius,center+radius)
    x = np.arange(width,dtype=np.float32)
    y = np.arange(center-radius,center+radius,dtype=np.float32)[:,None]
    # Use column-centred samples. This removes a long edge's constant brightness
    # when measuring motion along that edge. Integrate before reducing the width.
    rows = 42
    reach = 12
    count = (width+3)//4
    reduced = []
    for im in (ref,other):
        patch = cv2.resize(im[center-rows-reach:center+rows+reach], (count, 2*(rows+reach)),
                           interpolation=cv2.INTER_AREA).astype(np.float32)
        patch -= cv2.reduce(patch,0,cv2.REDUCE_AVG)
        reduced.append(patch)
    xx,dv=_matches(reduced,12,8,reach,.5,width)
    u=np.zeros(width,np.float32)
    v=u.copy()
    measured=np.zeros(width,bool)
    if len(xx)>1:
        v=np.interp(x,xx,dv).astype('f')
        present=np.zeros(width,np.uint8)
        present[xx.round().astype(int)]=1
        measured=cv2.dilate(present[None,:],np.ones((1,97),np.uint8))[0].astype(bool)
    base_v=v.copy()
    def summed(a,b):
        return cv2.reduce(cv2.multiply(a,b),0,cv2.REDUCE_AVG,dtype=cv2.CV_32F)
    sigma,span,iters = 1.4,26,2
    if os.environ.get('BOX_SPEED_TIER', '').strip().lower() == 'tier2_cpu' and width >= 1024:
        # 2x horizontal decimation (keeping 1x full vertical resolution!) — lateral
        # energy is smoothed over ±52 px anyway, so 2x horizontal cuts blur/Sobel/remap 2x.
        w2 = (width + 1) // 2
        x2 = np.arange(w2, dtype=np.float32)
        u2 = np.zeros(w2, np.float32)
        v2 = cv2.resize(v[None, :], (w2, 1), interpolation=cv2.INTER_AREA)[0]
        base_v2 = v2.copy()
        span2 = max(1, span // 2)
        a2, b2 = [cv2.GaussianBlur(cv2.resize(im, (w2, im.shape[0]), interpolation=cv2.INTER_AREA), (0, 0), sigmaX=sigma * 0.5, sigmaY=sigma) for im in (ref, other)]
        gx = cv2.Sobel(a2, cv2.CV_32F, 1, 0, scale=.125)[crop]
        gy = cv2.Sobel(a2, cv2.CV_32F, 0, 1, scale=.125)[crop]
        def energy2(f, g):
            return _spread(_spread(summed(f, g), span2), span2).ravel()
        p = energy2(gx, gx)
        q = energy2(gx, gy)
        r = energy2(gy, gy)
        reg = .18 + .0005 * (p + r)
        p += reg
        r += reg
        det = p * r - q * q
        for _ in range(iters):
            moved = cv2.remap(b2, np.broadcast_to(x2 + u2, (len(y), w2)), y + v2, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            error = cv2.subtract(a2[crop], moved, dtype=cv2.CV_32F)
            mean = _spread(cv2.reduce(error, 0, cv2.REDUCE_AVG), span2)
            error -= mean
            np.clip(error, -48, 48, out=error)
            mx, my = energy2(gx, error) - reg * u2, energy2(gy, error) + reg * (base_v2 - v2)
            du = (r * mx - q * my) / det
            dv = (p * my - q * mx) / det
            u2 += np.clip(du, -sigma * 0.5, sigma * 0.5)
            v2 += np.clip(dv, -sigma, sigma)
        cx2 = (det / r > 1.).astype(np.float32)
        cy2 = (det / p > 1.).astype(np.float32)
        xp = x2 * (width / float(w2))
        u = np.interp(x, xp, u2 * (width / float(w2))).astype(np.float32)
        v = np.interp(x, xp, v2).astype(np.float32)
        conf_x = np.interp(x, xp, cx2) > 0.5
        conf_y = (np.interp(x, xp, cy2) > 0.5) | measured
        return u, v, conf_x, conf_y
    a,b=[cv2.GaussianBlur(im,(0,0),sigma) for im in (ref,other)]
    gx=cv2.Sobel(a,cv2.CV_32F,1,0,scale=.125)[crop]
    gy=cv2.Sobel(a,cv2.CV_32F,0,1,scale=.125)[crop]
    def energy(f,g):
        return _spread(_spread(summed(f,g),span),span).ravel()
    p=energy(gx,gx)
    q=energy(gx,gy)
    r=energy(gy,gy)
    # A flat patch cannot determine motion, a line can constrain its normal only.
    reg=.18 + .0005*(p+r)
    p+=reg
    r+=reg
    det=p*r-q*q
    for _ in range(iters):
        moved=cv2.remap(b,np.broadcast_to(x+u,(len(y),width)),y+v,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        error=cv2.subtract(a[crop],moved,dtype=cv2.CV_32F)
        mean=_spread(cv2.reduce(error,0,cv2.REDUCE_AVG),span)
        error-=mean
        np.clip(error,-48,48,out=error)
        mx,my=energy(gx,error)-reg*u,energy(gy,error)+reg*(base_v-v)
        du=(r*mx-q*my)/det
        dv=(p*my-q*mx)/det
        u+=np.clip(du,-sigma,sigma)
        v+=np.clip(dv,-sigma,sigma)
    # Reject unsupported tangential motion and differences beyond the linearisation range.
    conf_x=det/r>1.
    conf_y=(det/p>1.)|measured
    return u,v,conf_x,conf_y

def profile(previous,head,center):
    radius=56
    halo=12
    if center-radius-halo<0 or len(head)<center+radius+halo or head.shape[1]<200:
        return None
    sl=slice(center-radius-halo,center+radius+halo)
    u,v,px,py=_part(previous[sl],head[sl],radius+halo,radius)
    def interpolate(a,p,limit):
        ix=np.flatnonzero(p & (np.abs(a)<limit))
        if len(ix)<32:return None
        target=np.arange(len(a))
        # Interpolate short unobserved intervals, preserve the pose in long gaps.
        d=np.where(p & (np.abs(a)<limit),0,len(a))
        left=np.minimum.accumulate(d-target)+target
        right=(np.minimum.accumulate((d+target)[::-1])-target[::-1])[::-1]
        fade=np.clip((320-np.minimum(left,right))/160,0.,1.)
        z=np.interp(target,ix,a[ix])*fade
        return z
    dx=interpolate(u,px,5.)
    dy=interpolate(v,py,14.)
    if dy is None:return None
    n_both=int(np.sum(px & py))
    if dx is not None and n_both>=96:
        # Choose the lateral slope once, after the inter-scan pose is known.
        return dx,_limit(dy,.022),n_both
    n_y=int(np.sum(py & (np.abs(v)<14.)))
    if n_y>=384:
        # Strong 1-D vertical support without enough 2-D corners for lateral X.
        return None,_limit(dy,.022),0
    return None


def correction(ref,new,center,h,hprev,prior,delta,x_delta,search,pose,prev_pose,rows,release=1.):
    # Actual intersection visible to the camera. The near profile is centred on
    # the cut, this measurement uses the forward half of the common texture.
    width = ref.shape[1]
    stop = min(len(ref),len(new))-center
    y = np.arange(56,stop,dtype=np.float32)[:,None]
    x = np.arange(width,dtype=np.float32)
    t = y / rows
    reach = 4
    count = (width+3)//4
    if os.environ.get('BOX_SPEED_TIER', '').strip().lower() == 'tier2_cpu' and width >= 1024:
        # Directly sample at 4x horizontally decimated coordinates after horizontal box filter
        # (avoids two full-width cv2.remap calls that were immediately resized 4x right after!).
        xs = (np.arange(count, dtype=np.float32) + 0.5) * (width / float(count)) - 0.5
        xi = np.clip(np.rint(xs).astype(np.int32), 0, width - 1)
        dx_s = (1 - t*t*(3-2*t)) * x_delta[xi]
        mx_s = xs + dx_s
        pp_s = prev_pose[xi] if np.ndim(prev_pose) > 0 else prev_pose
        my_a = y + center + pp_s - y / hprev * prior[xi]
        my_b = y + center + pose - search + (1 - y * release / h) * delta[xi]
        ref_f = cv2.boxFilter(ref, -1, (4, 1), normalize=True, borderType=cv2.BORDER_REPLICATE)
        new_f = cv2.boxFilter(new, -1, (4, 1), normalize=True, borderType=cv2.BORDER_REPLICATE)
        a_s = cv2.remap(ref_f, np.broadcast_to(xs, my_a.shape), my_a, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
        b_s = cv2.remap(new_f, mx_s, my_b, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
        a_s -= cv2.reduce(a_s, 0, cv2.REDUCE_AVG)
        b_s -= cv2.reduce(b_s, 0, cv2.REDUCE_AVG)
        reduced = [a_s, b_s]
    else:
        dx = (1 - t*t*(3-2*t))*x_delta
        mx = x + dx
        my = y+center+pose-search+(1-y*release/h)*delta
        a = cv2.remap(ref,np.broadcast_to(x,my.shape),y+center+prev_pose-y/hprev*prior,
                      cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        b = cv2.remap(new,mx,my,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        # A second observation of motion along the feed direction. Account for
        # the shift that is already applied and remeasure in the common image.
        reduced=[]
        for im in (a,b):
            sample=cv2.resize(im,(count,len(im)),interpolation=cv2.INTER_AREA).astype('f')
            sample-=cv2.reduce(sample,0,cv2.REDUCE_AVG)
            reduced.append(sample)
    half=16
    sites,offsets=_matches(reduced,half,10,reach,.65,width)
    good=np.abs(offsets)<=2
    sites,offsets=sites[good],offsets[good]
    if len(sites)<2:return np.zeros(width,np.float32)
    weight = 1-float(y.mean())*release/h
    s=np.array(sites)
    sampled=np.interp(x,s,offsets)
    indices=np.searchsorted(s,x).clip(1,len(s)-1)
    support=np.minimum(abs(s[indices-1]-x),abs(s[indices]-x))
    # Account for the linear relaxation towards the measured tail. Balance the two
    # projected residuals with the smallest possible worst-case mismatch.
    z=np.clip(2.-support/(half*4),0.,1.)*sampled/(1+weight)
    return cv2.boxFilter(z.astype('f')[None,:],-1,(65,1))[0]
