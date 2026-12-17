# VeloCast cost per 1,000 predictions

Prices: ca-central-1, 2026-12. Throughput measured on one vCPU: 110,555 batch rows/s, 73 single-row requests/s.

| Traffic per day | Before: per day | After: per day | Before: per 1k | After: per 1k | Saving |
|---|---|---|---|---|---|
| Pilot: 10k online + nightly forecast of 1,000 stations x 7 days | $6.25 | $5.20 | $0.03514 | $0.02922 | 17% |
| City: 1M online + 5M batch | $6.25 | $5.20 | $0.00104 | $0.00087 | 17% |
| Large: 20M online + 200M batch | $16.28 | $9.78 | $0.00007 | $0.00004 | 40% |

**Pilot: 10k online + nightly forecast of 1,000 stations x 7 days**

- before: EKS control plane $2.40; 2 x t3.medium on-demand, 24 h $2.23; NAT gateway $1.20; RDS db.t4g.micro $0.43
- after: EKS control plane $2.40; 2 x t3.medium on-demand, 24 h $2.23; Spot c6a.large, 0.27 node-hours $0.01; NAT instance (fck-nat) $0.14; RDS db.t4g.micro $0.43

**City: 1M online + 5M batch**

- before: EKS control plane $2.40; 2 x t3.medium on-demand, 24 h $2.23; NAT gateway $1.20; RDS db.t4g.micro $0.43
- after: EKS control plane $2.40; 2 x t3.medium on-demand, 24 h $2.23; Spot c6a.large, 0.28 node-hours $0.01; NAT instance (fck-nat) $0.14; RDS db.t4g.micro $0.43

**Large: 20M online + 200M batch**

- before: EKS control plane $2.40; 11 x t3.medium on-demand, 24 h $12.25; NAT gateway $1.20; RDS db.t4g.micro $0.43
- after: EKS control plane $2.40; 4 x t3.medium on-demand, 24 h $4.45; Spot c6a.large, 0.64 node-hours $0.02; NAT instance (fck-nat) $0.14; RDS db.t4g.micro $0.43; 7 x c6a.large on-demand, 4 h of peak $2.34

## When nobody is using it

| State | Per day | Per 30 days |
|---|---|---|
| running, no traffic | $5.20 | $156.04 |
| asleep (make sleep) | $2.54 | $76.18 |
| destroyed (make tf-destroy) | $0.00 | $0.00 |

Asleep, the EKS control plane is most of the bill. RDS storage and EBS snapshots are left out, as above.
