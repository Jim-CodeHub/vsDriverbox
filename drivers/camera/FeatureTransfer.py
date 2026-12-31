"""Keep compact features on one exposure when a translation is not locally supported."""
import cv2
import numpy as np

def find_routes(early,probe,step,rows):
    # A connected feature cut in half at the boundary leaves a local peak in
    # the difference of the two independently observed strips. Use the
    # difference signal itself as the noise reference, without a brightness test.
    w=early.shape[1]
    if w<64: return []
    err=cv2.absdiff(early,probe).astype('f')
    d=cv2.GaussianBlur(err,(3,3),.74)
    cut=int(np.searchsorted(rows,0))
    strip=err[cut-10:cut+10]
    # Fit the noise floor by the typical column of the neighbourhood.
    width=40
    
    level=np.sqrt(cv2.reduce(d*d,0,cv2.REDUCE_AVG))
    local=cv2.erode(level,np.ones((1,17),'B'))
    background=cv2.boxFilter(local,-1,(width,1)).ravel()
    peaks=strip.max(axis=0)
    floor=np.maximum(1.,background)
    peak_lowpass=d[cut-10:cut+10].max(axis=0)
    active=(peaks>7*floor) | ((peaks>6*floor) & (peak_lowpass>3*floor))
    strong=active | (peak_lowpass>3.5*floor)
    centers=np.flatnonzero(strong)
    if not len(centers):return []
    groups=np.split(centers,np.where(np.diff(centers)>width)[0]+1)
    output=[]
    for group in groups:
        if group[-1]-group[0]>4*width or not active[group].any():continue
        left=max(0,group[0]-width//2);right=min(w,group[-1]+width//2+1)
        # Both lateral edges and the new source hand-off have to pass through
        # the measured background. A dense or occluded region is ineligible.
        peak=peaks[group].max()
        if peak<5*max(1.,background[left:right].mean()):continue
        roi=d[:,left:right]
        sl=roi[cut+4:]
        row=sl.max(axis=1)
        cost=np.maximum.reduce([row[i:i+len(row)-10] for i in range(11)])
        low=int(np.argmin(cost))
        if cost[low]>.45*peak:continue
        mid=cut+4+low+5

        support=roi[cut:mid].max(axis=0)
        if (left and support[:6].max()>.55*peak) or (right<w and support[-6:].max()>.55*peak):continue
        output.append((int(left*step),int(right*step),int(rows[mid])))
    return output

def reserve(plans, width, occupied, margin):
    # Keep the complete footprint used to establish a feature on both
    # sides. Previously a trigger near the patch edge could split a landmark.
    output = []
    for i, (a,b,t) in enumerate(plans):
        left, right = max(0,a-margin), min(width,b+margin)
        if i:
            left=max(left,(a+plans[i-1][1])//2)
        if i+1 < len(plans):
            right=min(right,(b+plans[i+1][0])//2)
        for lo,hi in occupied:
            if hi<=a:
                left=max(left,hi)
            if lo>=b:
                right=min(right,lo)
        output.append((left,right,t))
    return output


def use_routes(plans,read,band):
    out=[]
    for left,right,cut in plans:
        left=max(0,left);right=min(right,band.shape[1])
        if right-left<16:continue
        h=cut+30
        before=read(h,left,right)
        new=band[:h,left:right]
        if before is None:continue
        # Confirm at native resolution that the disagreement has died
        # away. If its peak energy has not halved, carry the same real
        # exposure through this complete blend interval. No resampling.
        roi=slice(cut-10,cut+10)
        residual=cv2.GaussianBlur(cv2.absdiff(before[roi],new[roi]),(5,5),1.2)
        early=float(residual[:10].max())
        late=float(residual[10:].max())
        if early>0 and 2*late*late>=early*early:
            next_roi=slice(cut+10,cut+30)
            following=cv2.GaussianBlur(cv2.absdiff(before[next_roi],new[next_roi]),(5,5),1.2)
            if float(following.max())<=max(early,late):
                cut+=20
            else:
                h-=20
                before,new=before[:h],new[:h]
        else:
            h-=20
            before,new=before[:h],new[:h]
        # The measured transition is independent of the machine step.
        # Blend only across quiet rows, leaving sample positions unchanged.
        phase=np.clip((np.arange(h,dtype='f')-cut+10)/19,0,1)
        alpha=1-phase*phase*(3-2*phase)
        u=np.ones(right-left,'f')
        fade=min(len(u)//4,20)
        if left:u[:fade]=np.linspace(0,1,fade)
        if right<band.shape[1]:u[-fade:]=np.linspace(1,0,fade)
        weight=alpha[:,None]*u
        new[:]=np.rint(new+(before.astype('f')-new)*weight).astype(np.uint8)
        out.append([left,right,cut])
    return out
