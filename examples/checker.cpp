// SPJ 示例：浮点数答案，绝对/相对误差 <= 1e-6。
// argv[1]: 输入文件；argv[2]: 标准答案；argv[3]: 学生输出。
#include <algorithm>
#include <cmath>
#include <fstream>
#include <iostream>
#include <string>
int main(int argc, char** argv) {
    if (argc != 4) return 2;
    std::ifstream expected(argv[2]), actual(argv[3]);
    double e, a;
    if (!(expected >> e) || !std::isfinite(e)) return 2;
    if (!(actual >> a) || !std::isfinite(a)) return 1;
    std::string extra;
    if (actual >> extra) return 1;
    if (std::abs(e - a) <= 1e-6 * std::max(1.0, std::abs(e))) return 0;
    std::cerr << "答案超出误差范围";
    return 1;
}
