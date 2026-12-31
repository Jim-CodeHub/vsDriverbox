"""Check the projected overlap with a correction flat at both endpoints."""
import cv2
import numpy as np

def _window(t, radius):
    return cv2.boxFilter(t,-1,(2*radius+1,1),borderType=cv2.BORDER_REPLICATE)

def _motion(a, b, radius):
    """Column-normalized vertical displacement. An edge parallel to travel has no vote."""
    def total(t):
        return cv2.reduce(t,0,cv2.REDUCE_SUM)
    reach=3
    ref=a[reach:-reach]
    n=len(ref)
    ref=ref-cv2.reduce(ref,0,cv2.REDUCE_AVG)
    p=_window(total(ref*ref),radius)
    corr=[]
    for i in range(2*reach+1):
        sample=b[i:i+n]
        q=_window(total(sample*sample),radius)-_window(total(sample)**2/n,radius)
        cross=_window(total(ref*sample),radius)
        corr.append(cross/np.sqrt(np.maximum(p*q,.1)))
    corr=np.concatenate(corr)
    loc=corr.argmax(axis=0)
    x=np.arange(len(loc))
    k=loc.clip(1,2*reach-1)
    l,h,r=corr[k-1,x],corr[k,x],corr[k+1,x]
    motion=loc-reach+.5*(l-r)/np.minimum(-1e-5,l+r-2*h)
    ok=(h>.50)&(k==loc)&(p.ravel()>n*.015)
    return cv2.medianBlur(np.where(ok,motion,0.).astype('f')[None,:],5)[0]

def residual(a,b,d,h,pitch,rows, already_reduced=False):
    # Measure five partly overlapping strips. Width reduction is by integration,
    # while all rows along travel retain their native resolution.
    height = a.shape[0]
    width = len(d)
    if already_reduced:
        first, second = a.astype('f', copy=False), b.astype('f', copy=False)
    else:
        count=(width+3)//4
        first,second=[cv2.resize(z,(count,height),interpolation=cv2.INTER_AREA).astype('f') for z in (a,b)]
    span=height//4
    radius=max(1,round(pitch/8)+2)
    starts=np.linspace(0,height-span,5,dtype=int)
    samples=np.array([_motion(first[y:y+span],second[y:y+span],radius) for y in starts])
    # Share one pixel of vector error between the two orthogonal directions.
    # Spread only within the observed neighbourhood, then smooth the support.
    tolerance=np.sqrt(.5)
    r=radius//3
    el=np.ones((1,2*r+1),np.uint8)
    def excess(s):
        peak=np.maximum(0,s.max(0)-tolerance)+np.minimum(0,s.min(0)+tolerance)
        z=np.clip(peak,-tolerance,tolerance).astype('f')[None,:]
        support=np.maximum(0,cv2.dilate(z,el))+np.minimum(0,cv2.erode(z,el))
        return cv2.resize(cv2.blur(support,(radius-1,1)),(width,1))[0]
    def mean(v):return _window(v[None,:],pitch//2)[0]
    late=excess(samples[2:])
    early=excess(samples[:2])
    relax=mean(d)-d
    # Average the direct and locally smoothed predictions. The first term
    # fades linearly with Step. Only the forward residual needs a second weight.
    return (2./3.)*relax+.5*early, .5*(late+mean(late))-(1.-rows/(2*h))*relax/6.-.5*early

def refine(grid,source,phase,rows,d,step_height):
    from drivers.camera.OverlapHandoff import read_region, OverlapHandoff
    previous=grid._handoff.previous
    reach=grid.support+grid.support//3
    if previous is None or len(rows)<grid.x_blend_rows+grid.support:
        return d
    _,old,last,origin,scale,n,field,_=previous
    if len(old.x)!=len(source.x) or n<grid.x_blend_rows or not OverlapHandoff._covered(
            old,last,origin,scale,n,n+reach-1):
        return d
    from drivers.camera import GridSampler
    # Beyond the previous Step, lateral and arc weights have both vanished.
    # Only the separable tail remains, unless a contour override was applied.
    if (GridSampler.available(old) and getattr(old,'edge_evidence',None) is None
            and not getattr(old,'cloth_edge_adjustments',())):
        t=(origin+(n+rows[:reach])*scale).astype('f')
        ref=GridSampler.sample_rows(old,t*len(old.shifts)-.5,1-t*getattr(old,'feed_release',1.),last)
    else:
        ref=read_region(grid,old,last,origin,scale,n+rows[:reach],slice(None),field)
    proposed=grid._sample_regular(source,phase[:reach],rows[:reach],d,grid.last_x_field)
    height=len(source.shifts)
    delta,arc=residual(ref,proposed,d,height,grid.pitch,grid.x_blend_rows)
    # Do not let either term violate the original Step sampling bounds.
    candidate=d+delta
    low=max(height-1.02*step_height,source.first_col-(source.image.shape[1]-1))
    high=min(height-.98*step_height,source.first_col)
    candidate=np.clip(candidate,low,high).astype('f')
    ratio=(height-candidate*getattr(source,'feed_release',1.))/step_height
    room=np.maximum(0.,.02-np.abs(1.-ratio))
    # max |d(16 t² (1-t)²)/dt| = 16 / (3 sqrt(3)).
    limit=room*grid.x_blend_rows*(3.*np.sqrt(3.)/16.)
    source.feed_arc=np.clip(arc,-limit,limit).astype('f')
    return candidate
