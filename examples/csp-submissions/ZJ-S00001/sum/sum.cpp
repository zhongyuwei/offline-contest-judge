#include <cstdio>
int main() {
    freopen("sum.in", "r", stdin);
    freopen("sum.out", "w", stdout);
    long long a, b;
    if (scanf("%lld%lld", &a, &b) == 2) printf("%lld\n", a+b);
    return 0;
}
